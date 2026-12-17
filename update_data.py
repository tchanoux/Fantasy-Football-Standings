
import os
import base64
import xml.etree.ElementTree as ET
from collections import defaultdict

import pandas as pd
import requests
from nacl.public import PublicKey, SealedBox


# --------------------------------------------------
# SETTINGS AND CREDENTIALS
# --------------------------------------------------

YAHOO_CLIENT_ID = os.environ["YAHOO_CLIENT_ID"]
YAHOO_CLIENT_SECRET = os.environ["YAHOO_CLIENT_SECRET"]
YAHOO_REFRESH_TOKEN = os.environ["YAHOO_REFRESH_TOKEN"]
LEAGUE_KEY = os.environ["YAHOO_LEAGUE_KEY"]
GITHUB_TOKEN = os.environ["GH_SECRETS_TOKEN"]

GITHUB_REPO = "tchanoux/Fantasy-Football-Standings"
TOTAL_WEEKS = 17

YAHOO_TOKEN_URL = "https://api.login.yahoo.com/oauth2/get_token"
YAHOO_API_BASE = "https://fantasysports.yahooapis.com/fantasy/v2"
GITHUB_API_BASE = "https://api.github.com"


# --------------------------------------------------
# STEP 1: REFRESH YAHOO ACCESS TOKEN
# --------------------------------------------------

print("Connecting to Yahoo...")

token_response = requests.post(
    YAHOO_TOKEN_URL,
    auth=(YAHOO_CLIENT_ID, YAHOO_CLIENT_SECRET),
    data={
        "grant_type": "refresh_token",
        "refresh_token": YAHOO_REFRESH_TOKEN,
    },
    timeout=30,
)

token_response.raise_for_status()
token_data = token_response.json()

access_token = token_data["access_token"]

print("Yahoo authentication successful.")


# --------------------------------------------------
# STEP 2: SAVE ROTATED REFRESH TOKEN TO GITHUB
# --------------------------------------------------

new_refresh_token = token_data.get("refresh_token")

if new_refresh_token and new_refresh_token != YAHOO_REFRESH_TOKEN:
    print("Yahoo issued a new refresh token. Updating GitHub Secret...")

    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    public_key_url = (
        f"{GITHUB_API_BASE}/repos/{GITHUB_REPO}"
        "/actions/secrets/public-key"
    )

    key_response = requests.get(
        public_key_url, headers=headers, timeout=30
    )
    key_response.raise_for_status()
    key_data = key_response.json()

    public_key = PublicKey(base64.b64decode(key_data["key"]))
    sealed_box = SealedBox(public_key)

    encrypted_value = sealed_box.encrypt(
        new_refresh_token.encode("utf-8")
    )

    encrypted_value_b64 = base64.b64encode(
        encrypted_value
    ).decode("utf-8")

    secret_url = (
        f"{GITHUB_API_BASE}/repos/{GITHUB_REPO}"
        "/actions/secrets/YAHOO_REFRESH_TOKEN"
    )

    update_response = requests.put(
        secret_url,
        headers=headers,
        json={
            "encrypted_value": encrypted_value_b64,
            "key_id": key_data["key_id"],
        },
        timeout=30,
    )
    update_response.raise_for_status()

    print("GitHub refresh-token Secret updated.")


# --------------------------------------------------
# STEP 3: CONNECT TO YAHOO FANTASY FOOTBALL
# --------------------------------------------------

session = requests.Session()
session.headers.update({
    "Authorization": f"Bearer {access_token}",
    "Accept": "application/xml",
})

namespace = "{http://fantasysports.yahooapis.com/fantasy/v2/base.rng}"


def yahoo_get(url):
    response = session.get(url, timeout=30)
    response.raise_for_status()
    return ET.fromstring(response.text)


# --------------------------------------------------
# STEP 4: GET TEAMS
# --------------------------------------------------

print("Retrieving league teams...")

teams = []
team_map = {}

teams_url = (
    f"{YAHOO_API_BASE}/league/{LEAGUE_KEY}/teams"
)

teams_xml = yahoo_get(teams_url)

for team in teams_xml.findall(f".//{namespace}team"):
    key_node = team.find(f"{namespace}team_key")
    name_node = team.find(f"{namespace}name")

    if key_node is not None and name_node is not None:
        team_key = key_node.text
        team_name = name_node.text

        teams.append(team_key)
        team_map[team_key] = team_name

if not teams:
    raise RuntimeError(
        "No teams found. Check the Yahoo league key and API access."
    )

print(f"Found {len(teams)} teams.")


# --------------------------------------------------
# STEP 5: GET WEEKLY SCORES
# --------------------------------------------------

print("Retrieving weekly scores...")

scores = defaultdict(dict)
last_completed_week = 0

for week in range(1, TOTAL_WEEKS + 1):
    url = (
        f"{YAHOO_API_BASE}/league/{LEAGUE_KEY}"
        f"/scoreboard;week={week}"
    )

    try:
        root = yahoo_get(url)
    except requests.HTTPError as error:
        # A week may not be available yet.
        if error.response is not None and error.response.status_code == 404:
            continue
        raise

    week_has_data = False

    for team in root.findall(f".//{namespace}team"):
        key_node = team.find(f"{namespace}team_key")
        points_node = team.find(
            f".//{namespace}team_points/{namespace}total"
        )

        if (
            key_node is not None
            and points_node is not None
            and points_node.text
        ):
            scores[week][key_node.text] = float(points_node.text)
            week_has_data = True

    if week_has_data:
        last_completed_week = week

print(f"Data available through Week {last_completed_week}.")


# --------------------------------------------------
# STEP 6: CALCULATE STANDINGS
# --------------------------------------------------

wins = defaultdict(int)
losses = defaultdict(int)
points_for = defaultdict(float)

# Weeks 1-11: Head-to-head scoring
for week in range(1, min(12, last_completed_week + 1)):
    url = (
        f"{YAHOO_API_BASE}/league/{LEAGUE_KEY}"
        f"/scoreboard;week={week}"
    )

    root = yahoo_get(url)

    for matchup in root.findall(f".//{namespace}matchup"):
        matchup_teams = matchup.findall(f".//{namespace}team")

        if len(matchup_teams) != 2:
            continue

        t1_node = matchup_teams[0].find(f"{namespace}team_key")
        t2_node = matchup_teams[1].find(f"{namespace}team_key")

        if t1_node is None or t2_node is None:
            continue

        t1 = t1_node.text
        t2 = t2_node.text

        s1 = scores[week].get(t1, 0)
        s2 = scores[week].get(t2, 0)

        points_for[t1] += s1
        points_for[t2] += s2

        if s1 > s2:
            wins[t1] += 1
            losses[t2] += 1
        elif s2 > s1:
            wins[t2] += 1
            losses[t1] += 1


# Weeks 12-14: Top six teams by points get a win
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
# STEP 7: BUILD STANDINGS TABLE
# --------------------------------------------------

data = []

for team in teams:
    win_count = wins[team]
    loss_count = losses[team]
    pf = points_for[team]

    games = win_count + loss_count
    win_pct = round(win_count / games, 3) if games > 0 else 0

    data.append({
        "Team": team_map[team],
        "Wins": win_count,
        "Losses": loss_count,
        "Win %": win_pct,
        "Points For": round(pf, 1),
    })

df = pd.DataFrame(data)

df = df.sort_values(
    by=["Wins", "Points For"],
    ascending=False,
).reset_index(drop=True)

df.insert(0, "Rank", range(1, len(df) + 1))


# --------------------------------------------------
# STEP 8: IDENTIFY PLAYOFF TEAMS
# --------------------------------------------------

df["Playoff Status"] = ""

# Top four qualify automatically
df.loc[
    df["Rank"] <= 4,
    "Playoff Status"
] = "Clinched (Top 4)"

# Two wild cards: highest points among remaining teams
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
# STEP 9: SAVE DASHBOARD DATA
# --------------------------------------------------

df.to_json("data.json", orient="records", indent=2)

print("\nStandings updated successfully!")
print(df)
