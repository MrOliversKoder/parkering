# Parkering – parkering.ostor.no

Nettside for en gruppe der folk melder inn dårlig parkerte biler.

## Slik fungerer det
1. Man logger inn med en **gruppekode** (medlem, supermedlem eller admin) og et navn.
2. Man laster opp et bilde. Når det sendes inn, får saken et **6-sifret tall**.
3. Siden lager en **lapp** (`/kort/<tall>`) som skrives ut og legges bak frontruta: tekst, QR-kode og tallet.
4. Bileieren går til `parkering.ostor.no/yourcar`, skriver inn tallet og sendes til Facebook-innlegget.
5. **Medlem** må godkjennes av en admin på `/approve`. **Supermedlem** og **admin** trenger ikke godkjenning.

## Viktig om Facebook
Meta fjernet Groups API-et for tredjepartsapper i april 2024, så en app kan ikke poste rett inn i en Facebook-gruppe.
Derfor har siden to moduser (`FACEBOOK_MODE` i `.env`):

- `manual` (standard): Admin får tekst og bilde klart på `/approve`, legger ut i gruppen selv og limer inn lenken til innlegget. Redirecten bruker den lenken.
- `page`: Appen poster automatisk til en Facebook-**side** via Graph API (`FB_PAGE_ID` og `FB_PAGE_TOKEN`, tillatelsen `pages_manage_posts`). Lenken lagres automatisk.

## Oppsett
1. Kopier `.env.example` til `.env` og fyll ut kodene (og eventuelt Facebook-nøklene). `.env` ligger kun på serveren, aldri i GitHub.
2. `docker compose up -d`. Appen svarer på port **1920** (endre i `docker-compose.yml` om den er i bruk).
3. Sett reverse proxy (HTTPS) for `parkering.ostor.no` til `http://<server>:1920`.
4. Databasen og bildene ligger i volumet `parkering-data` (`/data`).

## Publisere i GitHub
```bash
git init && git add . && git commit -m "Første versjon"
git branch -M main
git remote add origin https://github.com/MrOliversKoder/parkering.git
git push -u origin main
```
Containeren henter repoet fra `GIT_REPOSITORY` i `docker-compose.yml`, installerer `requirements.txt` og kjører `__main__.py`.

## Personvern
Bildene legges ut offentlig i en gruppe. Be folk ta bilder uten lesbart nummerskilt. EXIF/GPS fjernes fra bildene ved opplasting, og avviste bilder slettes.
