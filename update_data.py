
import os
import base64
import requests
import pandas as pd
import xml.etree.ElementTree as ET

from collections import defaultdict
from requests.auth import HTTPBasicAuth
from nacl.public import PublicKey, SealedBox


# --------------------------------------------------
# CONFIGURATION: Read credentials from GitHub Secrets
# --------------------------------------------------

CLIENT_ID = os.environ["YAHOO_CLIENT_ID"]
CLIENT_SECRET = os.environ["YAHOO_CLIENT_SECRET"]
LEAGUE_KEY = os.environ["YAHOO_LEAGUE_KEY"]
REFRESH_TOKEN = os.environ["YAHOO_REFRESH_TOKEN"]
GH_TOKEN = os.environ["GH_SECRETS_TOKEN"]

GITHUB_REPO = "tchanoux/Fantasy-Football-Standings"
YAHOO_TOKEN_URL = "https://api.login.yahoo.com/oauth2/get_token"
YAHOO_API_BASE = "https://fantasysports.yahooapis.com/fantasy/v2"
TOTAL_WEEKS = 17

NAMESPACE = "{http://fantasysports.yahooapis.com/fantasy/v2/base.rng}"


# --------------------------------------------------
# STEP 1: Refresh Yahoo access token
# --------------------------------------------------

print("Authenticating with Yahoo...")

token_response = requests.post(
    YAHOO_TOKEN_URL,
    auth=HTTPBasicAuth(CLIENT_ID, CLIENT_SECRET),
    data={
        "grant_type": "refresh_token",
        "redirect_uri": "oob",
        "refresh_token": REFRESH_TOKEN,
    },
    timeout=30,
)

if not token_response.ok:
    raise RuntimeError(
        f"Yahoo authentication failed: "
        f"HTTP {token_response.status_code}: {token_response.text[:500]}"
    )

token_data = token_response.json()
ACCESS_TOKEN = token_data["access_token"]

print("Yahoo authentication successful.")


# --------------------------------------------------
# STEP 2: Save a rotated refresh token if Yahoo sends one
# --------------------------------------------------

new_refresh_token = token_data.get("refresh_token")

if new_refresh_token and new_refresh_token != REFRESH_TOKEN:
    print("Yahoo issued a new refresh token. Updating GitHub Secret...")

    headers = {
        "Authorization": f"Bearer {GH_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    key_url = (
        f"https://api.github.com/repos/{GITHUB_REPO}"
        "/actions/secrets/public-key"
    )

    key_response = requests.get(key_url, headers=headers, timeout=30)
    key_response.raise_for_status()

    key_data = key_response.json()

    public_key = PublicKey(
        base64.b64decode(key_data["key"])
    )

    encrypted_value = SealedBox(public_key).encrypt(
        new_refresh_token.encode("utf-8")
    )

    encrypted_value_b64 = base64.b64encode(
        encrypted_value
    ).decode("utf-8")

    update_url = (
        f"https://api.github.com/repos/{GITHUB_REPO}"
        "/actions/secrets/YAHOO_REFRESH_TOKEN"
    )

    update_response = requests.put(
        update_url,
        headers=headers,
        json={
            "encrypted_value": encrypted_value_b64,
            "key_id": key_data["key_id"],
        },
        timeout=30,
    )

    if update_response.status_code not in (201, 204):
        raise RuntimeError(
            "Could not update the Yahoo refresh-token GitHub Secret: "
            f"HTTP {update_response.status_code}: "
            f"{update_response.text[:500]}"
        )

    print("GitHub refresh-token Secret successfully updated.")


# --------------------------------------------------
# STEP 3: Set up Yahoo API session
# --------------------------------------------------

session = requests.Session()
session.headers.update({
    "Authorization": f"Bearer {ACCESS_TOKEN}",
    "Accept": "application/xml",
})

def get_yahoo_xml(url):
    response = session.get(url, timeout=30)

    if response.status_code in (400, 404):
        return None

    response.raise_for_status()

    try:
        return ET.fromstring(response.text)
    except ET.ParseError:
        return None


# --------------------------------------------------
# STEP 4: Get league teams
# --------------------------------------------------

print("Retrieving league teams...")

teams_url = f"{YAHOO_API_BASE}/league/{LEAGUE_KEY}/teams"
teams_xml = get_yahoo_xml(teams_url)

if teams_xml is None:
    raise RuntimeError("Could not retrieve the Yahoo league teams.")

teams = []
team_map = {}

for team in teams_xml.findall(f".//{NAMESPACE}team"):
    team_key = team.findtext(f"{NAMESPACE}team_key")
    team_name = team.findtext(f"{NAMESPACE}name")

    if team_key and team_name:
        teams.append(team_key)
        team_map[team_key] = team_name

if not teams:
    raise RuntimeError(
        "No teams were returned. Check your Yahoo league key and permissions."
    )

print(f"Found {len(teams)} teams.")


# --------------------------------------------------
# STEP 5: Retrieve weekly scores and matchups
# --------------------------------------------------

scores = defaultdict(dict)
scoreboards = {}
last_completed_week = 0

print("Retrieving weekly scores...")

for week in range(1, TOTAL_WEEKS + 1):

    url = (
        f"{YAHOO_API_BASE}/league/{LEAGUE_KEY}"
        f"/scoreboard;week={week}"
    )

    root = get_yahoo_xml(url)

    if root is None:
        continue

    scoreboards[week] = root
    week_has_data = False

    for team in root.findall(f".//{NAMESPACE}team"):

        team_key = team.findtext(f"{NAMESPACE}team_key")

        points_node = team.find(
            f".//{NAMESPACE}team_points/{NAMESPACE}total"
        )

        if (
            team_key
            and points_node is not None
            and points_node.text is not None
        ):
            scores[week][team_key] = float(points_node.text)
            week_has_data = True

    if week_has_data:
        last_completed_week = week

print(f"Data available through Week {last_completed_week}.")


# --------------------------------------------------
# STEP 6: Calculate regular-season standings
# --------------------------------------------------

wins = defaultdict(int)
losses = defaultdict(int)
points_for = defaultdict(float)


# Weeks 1-11: Head-to-head scoring

for week in range(1, min(12, last_completed_week + 1)):

    root = scoreboards.get(week)

    if root is None:
        continue

    for matchup in root.findall(f".//{NAMESPACE}matchup"):

        matchup_teams = matchup.findall(f".//{NAMESPACE}team")

        if len(matchup_teams) != 2:
            continue

        team1 = matchup_teams[0].findtext(f"{NAMESPACE}team_key")
        team2 = matchup_teams[1].findtext(f"{NAMESPACE}team_key")

        if not team1 or not team2:
            continue

        score1 = scores[week].get(team1, 0)
        score2 = scores[week].get(team2, 0)

        points_for[team1] += score1
        points_for[team2] += score2

        if score1 > score2:
            wins[team1] += 1
            losses[team2] += 1

        elif score2 > score1:
            wins[team2] += 1
            losses[team1] += 1


# Weeks 12-14: Top six receive a win;
# bottom six receive a loss.

for week in range(12, min(15, last_completed_week + 1)):

    ranked = sorted(
        scores[week].items(),
        key=lambda item: item[1],
        reverse=True,
    )

    top_six = {team for team, points in ranked[:6]}

    for team, points in ranked:

        points_for[team] += points

        if team in top_six:
            wins[team] += 1
        else:
            losses[team] += 1


# --------------------------------------------------
# STEP 7: Build standings table
# --------------------------------------------------

data = []

for team in teams:

    team_wins = wins[team]
    team_losses = losses[team]
    team_points = points_for[team]

    games = team_wins + team_losses

    win_pct = (
        round(team_wins / games, 3)
        if games > 0
        else 0
    )

    data.append({
        "Team": team_map[team],
        "Wins": team_wins,
        "Losses": team_losses,
        "Win %": win_pct,
        "Points For": round(team_points, 1),
    })


df = pd.DataFrame(data)

df = df.sort_values(
    by=["Wins", "Points For"],
    ascending=False,
).reset_index(drop=True)

df.insert(0, "Rank", range(1, len(df) + 1))


# --------------------------------------------------
# STEP 8: Determine playoff qualification
# --------------------------------------------------

df["Playoff Status"] = ""

# Top four teams qualify automatically.

df.loc[
    df["Rank"] <= 4,
    "Playoff Status"
] = "Clinched (Top 4)"

# Two wild cards: highest Points For among remaining teams.

remaining = df[df["Rank"] > 4].copy()

remaining = remaining.sort_values(
    by="Points For",
    ascending=False,
)

wildcards = remaining.head(2)["Team"].tolist()

df.loc[
    df["Team"].isin(wildcards),
    "Playoff Status"
] = "Wild Card"


# --------------------------------------------------
# STEP 9: Save updated dashboard data
# --------------------------------------------------

print("\nFinal standings:")
print(df.to_string(index=False))

df.to_json(
    "data.json",
    orient="records",
    indent=2,
)

print("\ndata.json successfully updated!")
