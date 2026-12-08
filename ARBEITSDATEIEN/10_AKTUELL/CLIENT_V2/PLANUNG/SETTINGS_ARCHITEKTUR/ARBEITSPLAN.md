# Client V2 – separate Settings-Arbeitsstrecke (2026-12-08)

Branch: feat/v2-settings-client-architecture. Vorläufige lokale Basis: 22b28134b5f2fcd792d1b5df89df1147e21cec89 (feat/ap-ux-abnahme-r01). Die Basis enthält den jüngsten lokalen UX-Kandidaten, ist nicht dadurch abgenommen. Vor Codearbeit und Integration gegen den tatsächlich freigegebenen feat/client-v2-Stand und die offenen Paketlinien prüfen. Keine Änderungen an deren Branches.

Server-Gegenstück: feat/v2-settings-architecture im getrennten Server-Repository. Serverarbeit S-A bis S-E und S-G separat; keine Serverimplementierung in diesem Repository.

| Phase | Aufgabe | Gate |
|---|---|---|
| C-A | Vollständiges statisches Clientinventar, lokale vs. remote Werte, bestehende Settings-/Profilpfade, Komponentenoptionen | nachvollziehbarer Katalog, Review |
| C-B | Client-Zielarchitektur: lokale Registry, Remote-Adapter, DSW, Darstellung, Fehler, Quellen, Rechte, Migration | freigegebener versionierter Serververtrag plus Nutzerfreigabe |
| C-C | Implementierung in isoliertem Arbeitsbranch; keine Server-Defaults oder Constraints als konkurrierende Wahrheit | Pakettests, nachgewiesene Kompatibilität |
| C-D | Native Windows-, GUI-, Protokoll-, Profil-/Persistenz- und Regressionstests | unabhängiger Review |
| C-E | Integration nach expliziter Freigabe in feat/client-v2 | verifizierter Parent, angenommener Kandidat, kein Main/Release |

Serververtrag: kanonische IDs, Typen, Einheiten, Default-Provenienz, Scope, Rechte, zulässige Facetten, requested/effective/source/locked/pending, Apply-Policy, Revisionen, API- und WS-Schema, Migration, Fehlerfälle und Fixtures. Keine vorweggenommene Implementierung. Lokale Einstellungen gehören ausschließlich dem Client. Servereinstellungen werden durch die Servermetadaten definiert; UI-Gruppierung ist keine Berechtigung. Bestehende DSW/DIE/Overlay-Integration und UX-Kandidat schützen; Lizenz-/CI-/Reviewgrenzen bleiben erhalten.

C-A ist unabhängig möglich, aber in diesem Auftrag wird der Serverkatalog fortgesetzt. C-B/C-C warten auf freigegebenen Serververtrag. Fortschritt und Status werden je Run im Branch versioniert, Nachweise und Reviews getrennt; bestehende V2-Governance bleibt unverändert. Keine automatische Promotion, kein Push/Merge/Main/Deployment/Release. Gemeinsames Release-Gate erst nach beiden Abnahmen.
