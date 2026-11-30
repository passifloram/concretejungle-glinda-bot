"""Glinda — nouveaux sujets de f9 et nouveaux messages de t2685 uniquement."""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit, parse_qs

import requests
from bs4 import BeautifulSoup

BASE = "https://concretejungle.forumactif.com"
GUESTS_URL = BASE + "/f9-foreign-affairs"
SUPPORT_URL = BASE + "/t2685-we-got-you-demandes-d-accompagnement"
STATE_FILE = Path("posted_glinda.json")
MAX_PAGES = 200
TEAM_INTEGRATION_ROLE_ID = "1576684333740200007"


class BotError(Exception):
    """Message d'erreur sans URL secrète."""


def page_number(url, kind, identifier):
    parsed = urlsplit(urljoin(BASE, url))
    if parsed.scheme != "https" or parsed.netloc != urlsplit(BASE).netloc:
        return None
    match = re.fullmatch(rf"/{kind}{identifier}(?:p(\d+))?(?:-[^/]*)?/?", parsed.path)
    if not match:
        return None
    start = parse_qs(parsed.query).get("start", ["0"])[0]
    if not start.isdecimal():
        return None
    return int(match.group(1) or start)


def fetch_page(session, url, kind, identifier):
    try:
        response = session.get(url, timeout=(10, 30))
    except requests.RequestException as error:
        raise BotError(f"Lecture du forum impossible ({type(error).__name__}).") from None
    if response.status_code != 200:
        raise BotError(f"Lecture du forum impossible (HTTP {response.status_code}).")
    if page_number(response.url, kind, identifier) is None:
        raise BotError("Page inaccessible aux invités ou redirection inattendue. Historique conservé.")
    soup = BeautifulSoup(response.content, "html.parser")
    if soup.select_one('form[name="form_login"], form#panel-password'):
        raise BotError("Page réservée aux membres : ouvrir sa lecture aux invités.")
    return soup


def parse_guests(soup, page_url):
    rows = soup.select(".topicslist_row")
    if not rows:
        raise BotError("Liste des sujets non reconnue : aucune initialisation automatique.")
    events = {}
    for row in rows:
        # Les annonces globales apparaissent dans toutes les catégories.
        classes = " ".join(row.get("class", []))
        label = row.select_one(".topic-type")
        if "global" in classes or (label and "globale" in label.get_text().lower()):
            continue
        link = row.select_one("a.topictitle[href]")
        if not link:
            continue
        url = urljoin(page_url, link["href"])
        parsed = urlsplit(url)
        if parsed.netloc != urlsplit(BASE).netloc:
            continue
        match = re.match(r"^/t(\d+)(?:p\d+)?(?:-|/?$)", parsed.path)
        if not match:
            continue
        identifier = match.group(1)
        events[identifier] = {
            "id": identifier,
            "title": link.get_text(" ", strip=True),
            "url": BASE + re.sub(r"^(\/t\d+)p\d+", r"\1", parsed.path),
        }
    return events


def parse_support(soup, page_url):
    events = {}
    for post in soup.select('.post_row[id]'):
        match = re.fullmatch(r"p([1-9]\d*)", post.get("id", ""))
        if not match:
            continue  # Exclut notamment les publicités p0.
        identifier = match.group(1)
        author = post.select_one(".post_head .post_pseudo strong")
        if author is None:
            author = post.select_one(".post_head .post_pseudo")
        events[identifier] = {
            "id": identifier,
            "title": "Nouvelle demande d’accompagnement",
            "author": author.get_text(" ", strip=True) if author else "Un membre",
            "url": page_url.split("#")[0] + f"#{identifier}",
        }
    if not events:
        raise BotError("Aucun message identifiable dans t2685 : historique conservé.")
    return events


def scan(session, source):
    kind, identifier, initial, parser = (
        ("f", 9, GUESTS_URL, parse_guests) if source == "guests"
        else ("t", 2685, SUPPORT_URL, parse_support)
    )
    queue = [initial]
    visited = set()
    events = {}
    while queue:
        url = queue.pop(0)
        number = page_number(url, kind, identifier)
        if number in visited:
            continue
        if len(visited) >= MAX_PAGES:
            raise BotError("Limite de pagination atteinte : historique conservé.")
        visited.add(number)
        soup = fetch_page(session, url, kind, identifier)
        events.update(parser(soup, url))
        # Ne suit ni les liens de sujets voisins ni la pagination d'un autre forum.
        for link in soup.select('.pagination a[href], a[rel="next"][href], a[rel="last"][href]'):
            target = urljoin(url, link["href"])
            offset = page_number(target, kind, identifier)
            if offset is not None and offset not in visited:
                queue.append(target.split("#")[0])
    return events


def load_state(path):
    if not path.exists():
        return {"schema": 1, "guests": None, "support": None}
    try:
        state = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise BotError("Historique illisible : arrêt pour éviter de republier les anciennes alertes.") from None
    if not isinstance(state, dict) or state.get("schema") != 1:
        raise BotError("Format de l'historique invalide.")
    for key in ("guests", "support"):
        if key not in state:
            raise BotError("Historique incomplet.")
        value = state[key]
        if value is not None and (not isinstance(value, list) or
                any(not isinstance(item, str) or not item.isdecimal() for item in value)):
            raise BotError("Identifiants invalides dans l'historique.")
    return state


def save_state(path, state):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def payload(source, event, role_id=TEAM_INTEGRATION_ROLE_ID):
    if not isinstance(role_id, str) or not re.fullmatch(r"[1-9][0-9]{16,19}", role_id):
        raise BotError("TEAM_INTEGRATION_ROLE_ID doit contenir l'identifiant numérique du rôle Discord.")
    if source == "guests":
        title = "💬 " + event["title"]
        description = (
            "Un invité a posé une question dans **Foreign Affairs** !\n"
            "Venez lui donner un coup de pouce et lui faire une place dans la jungle. 🌷"
        )
        color = 0x8B83BD
    else:
        title = "🤝 Nouvelle demande d’accompagnement"
        description = (
            "Une nouvelle demande d’accompagnement est arrivée dans **We got you** !"
        )
        color = 0xA94F7B
    embed = {
        "title": title[:256], "url": event["url"], "description": description,
        "color": color, "timestamp": datetime.now(timezone.utc).isoformat(),
        "footer": {"text": "Concrete Jungle — Glinda • Accueil & entraide"},
    }
    if source == "support":
        embed["fields"] = [{"name": "Message de", "value": event["author"][:1024], "inline": True}]
    return {
        "username": "Glinda Bot",
        "content": f"📢 <@&{role_id}>",
        "allowed_mentions": {"parse": [], "roles": [role_id]},
        "embeds": [embed],
    }


def send_discord(session, webhook, data):
    for attempt in range(3):
        try:
            response = session.post(webhook, params={"wait": "true"}, json=data,
                                    timeout=(10, 30), allow_redirects=False)
        except requests.RequestException as error:
            raise BotError(f"Envoi Discord non confirmé ({type(error).__name__}).") from None
        if response.status_code == 429 and attempt < 2:
            try:
                delay = float(response.json()["retry_after"])
            except (ValueError, KeyError, TypeError):
                raise BotError("Discord limite les envois : nouvel essai au prochain passage.") from None
            if not 0 <= delay <= 30:
                raise BotError("Discord demande d'attendre : nouvel essai au prochain passage.")
            time.sleep(delay + 0.25)
            continue
        if response.status_code != 200:
            raise BotError(f"Envoi Discord non confirmé (HTTP {response.status_code}).")
        try:
            message = response.json()
        except ValueError:
            raise BotError("Réponse Discord sans confirmation exploitable.") from None
        if not isinstance(message, dict) or not message.get("id"):
            raise BotError("Identifiant du message Discord absent.")
        return


def run(session, webhook, state_path=STATE_FILE, dry_run=False, role_id=TEAM_INTEGRATION_ROLE_ID):
    state = load_state(state_path)
    failed = False
    for source in ("guests", "support"):
        try:
            events = scan(session, source)
            if dry_run:
                status = "initialisation à faire" if state[source] is None else f"{len(set(events) - set(state[source]))} nouveauté(s)"
                print(f"{source} : {len(events)} élément(s), {status}. Aucun envoi, aucun historique modifié.")
                continue
            if state[source] is None:
                state[source] = sorted(events, key=int)
                save_state(state_path, state)
                print(f"{source} : {len(events)} élément(s) enregistrés au démarrage, aucune alerte ancienne.")
                continue
            known = set(state[source])
            for identifier in sorted(set(events) - known, key=int):
                send_discord(session, webhook, payload(source, events[identifier], role_id))
                state[source].append(identifier)
                save_state(state_path, state)
                print(f"{source} : alerte {identifier} confirmée et enregistrée.")
        except BotError as error:
            print(f"{source} : {error}")
            failed = True
    return 1 if failed else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Lire seulement : aucun envoi Discord ni changement d'historique.")
    args = parser.parse_args()
    webhook = os.getenv("DISCORD_WEBHOOK_GLINDA", "").strip()
    if not args.dry_run:
        parsed = urlsplit(webhook)
        if (parsed.scheme != "https" or parsed.netloc not in {"discord.com", "discordapp.com"}
                or not re.fullmatch(r"/api(?:/v\d+)?/webhooks/\d+/[\w.-]+", parsed.path)
                or parsed.query or parsed.fragment):
            raise BotError("Le secret DISCORD_WEBHOOK_GLINDA est absent ou invalide : utiliser l'URL d'un webhook Discord de salon texte.")
    session = requests.Session()
    session.headers["User-Agent"] = "Mozilla/5.0 (compatible; ConcreteJungle-Glinda/1.0)"
    return run(session, webhook, dry_run=args.dry_run,
               role_id=os.getenv("TEAM_INTEGRATION_ROLE_ID", TEAM_INTEGRATION_ROLE_ID).strip())


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (BotError, OSError) as error:
        print(str(error) if isinstance(error, BotError) else "Impossible de lire ou sauvegarder l'historique.")
        sys.exit(1)
