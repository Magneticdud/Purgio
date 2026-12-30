# Purgio

Purgio ti aiuta a liberare spazio nella casella di posta via IMAP: trova i messaggi più
pesanti e i mittenti/destinatari che occupano più spazio, e ti permette di eliminarli,
archiviarli o creare regole per il futuro.

Licenza: [AGPL-3.0-or-later](LICENSE).

> [!CAUTION]
> **Esclusione di responsabilità.** Purgio sposta ed elimina messaggi dalla tua casella di
> posta. Il software è fornito **"così com'è", senza alcuna garanzia**, come previsto dagli
> articoli 15 e 16 della licenza AGPL-3.0. L'autore **non si assume alcuna responsabilità**
> per messaggi persi, eliminati o spostati per errore, nemmeno se Purgio dovesse cancellare
> tutta la tua posta. Usalo a tuo rischio, fai un backup della casella prima di usarlo e
> controlla sempre l'anteprima prima di applicare le azioni.

## Cosa tocca e cosa no

- Analizza e modifica **solo INBOX e la cartella della posta inviata**.
- Il comando `archive` crea se necessario le cartelle annuali e vi sposta i messaggi.
  `undo` può riportarli alla cartella di origine.
- "Elimina" significa **spostare nel Cestino**, mai cancellare definitivamente.
- I messaggi con la stella (`\Flagged`) sono sempre protetti.

## Come funziona (obiettivo)

1. **Scansione** di INBOX e Inviata negli ultimi N mesi (default 6), solo metadati:
   dimensione, data, mittente, destinatari, oggetto. I corpi non vengono scaricati.
2. **Più grandi**: i singoli messaggi ordinati per dimensione.
3. **Corrispondenti**: gli indirizzi raggruppati per spazio occupato, con ricevute, inviate
   e non lette.
4. Per ogni indirizzo puoi:
   - eliminare i messaggi uno per uno o tutti insieme;
   - archiviarli in `Archivio/<ANNO>`;
   - metterlo in **whitelist**: non verrà più proposto;
   - metterlo in **redlist**: i suoi messaggi andranno nel Cestino alla prossima esecuzione;
   - "tieni solo le ultime N", "elimina dopo X giorni" (già disponibili nel file di
     configurazione, vedi [Regole](#regole-e-anteprima-purgio-plan));
   - (in seguito) "archivia sempre", disiscrizione tramite `List-Unsubscribe`.
5. Le azioni si accumulano in una coda e vengono applicate solo dopo la tua conferma, e
   vengono registrate così da poterle annullare.

Le regole sono salvate solo in locale.

## Stato

In sviluppo. Comandi disponibili:

- `purgio scan`: classifica dei messaggi e dei corrispondenti più ingombranti (sola
  lettura: le cartelle vengono aperte in readonly e il flag "letto" non cambia);
- `purgio backup`: copia completa di INBOX e Inviata in una cartella locale o di rete
  (sola lettura sulla casella);
- `purgio archive`: archivia per anno sul server IMAP un dominio in whitelist;
- `purgio plan`: anteprima di cosa andrebbe nel Cestino secondo le regole, raggruppata per
  dominio o indirizzo (sola lettura);
- `purgio trash`: sposta nel Cestino ciò che le regole indicano: i messaggi vecchi e
  pesanti più la lista rossa (questo **modifica** la casella, vedi sotto);
- `purgio runs`, `purgio undo`, `purgio restore`: elenco delle esecuzioni di `trash` e
  modi per tornare indietro (vedi sotto).

## Archivio annuale IMAP

Con `whitelist = ["*@istruzione.it"]` nelle regole, puoi vedere l'anteprima con:

```sh
uv run purgio archive --domain istruzione.it --older-than-days 91
```

Include ogni dimensione, sia ricevute sia inviate (anche se un solo destinatario
corrisponde). Usa `--no-sent` per limitarti alle ricevute. Esclude messaggi con stella,
parole protette o data mancante. L'anno segue la data interna IMAP, con ripiego sulla
data dell'intestazione. Il separatore delle cartelle dipende dal server.

Per spostare i messaggi aggiungi `--yes` e indica la cartella di backup con `--to`
se manca nella configurazione. Il comando ripete la scansione, verifica la copia di
sicurezza e registra gli spostamenti per `runs` e `undo`. Le cartelle annuali
restano sullo stesso server e occupano quota. La whitelist da sola non sposta nulla.

## Backup

Prima di togliere qualsiasi cosa dalla casella, Purgio la salva. Il backup è la rete di
sicurezza su cui si appoggerà tutto il resto: **nessun messaggio verrà spostato nel Cestino
se non è già presente e verificato nel backup**.

```sh
uv run purgio backup --host imappro.zoho.eu --user tu@example.com --to /mnt/nas/posta
```

- Ogni messaggio diventa un file `.eml` (formato standard: si apre con Thunderbird,
  Outlook o qualsiasi client), in `<account>/<cartella>/<anno>/<data>_<hash>.eml`.
- Il file viene scritto, sincronizzato su disco e **riletto**: il messaggio conta come
  salvato solo se lo SHA-256 coincide con quello scaricato.
- Nell'archivio Purgio **scrive e basta**: non cancella e non sovrascrive mai un file.
  Si sposa bene con snapshot (TrueNAS/ZFS) e backup deduplicati (borg, restic).
- È **incrementale**: le esecuzioni successive scaricano solo i messaggi nuovi.
- L'indice (SQLite) sta sul PC in `~/.local/share/purgio/`, non sulla share: SQLite su
  SMB/NFS può dare problemi di lock. C'è un indice per ogni coppia account/cartella di
  destinazione.
- `--limit N` per una prova, `--months N` per salvare solo gli ultimi mesi.
- Se il server rifiuta qualche messaggio, Purgio riprova, isola quello problematico,
  prosegue con gli altri e lo segnala alla fine.

La cartella di destinazione deve essere già montata (ad esempio una share SMB o NFS del
NAS in `/etc/fstab` o con un automount).

## Liberare spazio: `purgio trash`

```sh
# anteprima: non tocca nulla
uv run purgio trash --host imappro.zoho.eu --user tu@example.com --to /mnt/nas/posta \
    --min-size-mb 10 --older-than-days 90 --target-gb 2
# stesso comando con --yes per procedere davvero
```

- Applica le [regole](#regole-e-anteprima-purgio-plan) del file di configurazione: la
  regola base sceglie i messaggi più pesanti tra quelli più vecchi di N giorni, fino al
  target (`--target-gb`, che limita **solo** la regola base); a questi si aggiungono
  sempre la lista rossa e le scadenze per indirizzo, che contano nel totale, mentre la
  lista bianca non viene mai toccata. Senza file valgono 20 MB e 365 giorni;
  `--min-size-mb` e `--older-than-days` vincono sul file. La prima riga dell'anteprima
  dice quali regole sta usando (`Regole: [rules] + account «lavoro»`, oppure `solo
  [rules]`).
  `plan` e `trash` accettano `--min-size-mb` da zero in su. Se specifichi
  `--target-gb`, il valore deve corrispondere ad almeno un byte.
- Restano sempre al loro posto i messaggi con la stella e quelli con parole come
  fattura, contratto, preventivo, ordine, PEC, ricevuta, bonifico, F24, DDT nell'oggetto
  (l'elenco si cambia nel file), **anche se sono in lista rossa**.
- Con `--yes`: prima salva i messaggi nell'archivio, poi **riverifica l'hash di ogni
  copia** e sposta nel Cestino solo quelli verificati. Se l'UIDVALIDITY della cartella è
  cambiato si ferma.
- Se uno spostamento fallisce, `trash` e `undo` mostrano il motivo, proseguono con
  gli altri gruppi e restituiscono codice 1. Dopo un MOVE rifiutato controllano
  quali UID restano in origine. Quelli scomparsi hanno esito incerto, come le copie
  create con COPY se la rimozione in origine non è confermata. Questi UID vengono
  segnalati ed esclusi dal registro. Prima di riprovare verifica entrambe le cartelle
  per evitare doppioni.
- Ogni spostamento confermato viene registrato nell'indice locale (tabella `moves`), per poterlo
  annullare.

## Regole e anteprima: `purgio plan`

Di default va nel Cestino ciò che è **scaduto** (regola base); tu indichi le eccezioni
nella sezione `[rules]` del [file di configurazione](#file-di-configurazione):

```toml
[rules]
min_size_mb = 20                 # regola base: almeno 20 MB…
older_than_days = 365            # …e più vecchi di un anno
whitelist = ["capo@example.com", "*@cliente.it"]       # «tieni»: mai proposti
redlist = ["newsletter@negozio.example"]               # nel Cestino alla prossima esecuzione
add_protected_keywords = ["rogito", "perizia"]         # oltre a fattura, contratto…
# protected_keywords = ["fattura", "contratto"]        # sostituisce l'elenco predefinito

[rules.delete_after_days]        # elimina dopo X giorni, a prescindere dalla dimensione
"*@notifiche.example" = 30

[rules.keep_last]                # tieni solo gli ultimi N messaggi di ogni indirizzo
                                 # (N ricevuti da lui e, a parte, N inviati a lui)
"report@fornitore.example" = 5

[account.lavoro.rules]           # regole in più per un solo account
whitelist = ["socio@ditta.it"]
```

```sh
uv run purgio plan               # anteprima: si collega in sola lettura
uv run purgio trash              # stessa scelta, con l'elenco dei messaggi
uv run purgio trash --yes        # procede davvero (backup verificato, poi Cestino)
```

- Un indirizzo si scrive per intero (`capo@example.com`) o per dominio (`*@cliente.it`,
  senza sottodomini). Maiuscole e minuscole non contano. Un refuso (`cliente.it` senza
  `*@`, chiave sconosciuta) è un errore, non viene ignorato.
- La regola per l'indirizzo esatto vince su quella del dominio: con `*@cliente.it` in
  lista bianca e `noreply@cliente.it` in lista rossa, le notifiche vanno nel Cestino e il
  resto del dominio resta.
- Lo stesso indirizzo non può stare in due liste nella stessa sezione.
- I giorni (`older_than_days`, `delete_after_days`, `--older-than-days`) sono al massimo
  36500 (cento anni): un valore più grande è un errore.
- Le parole protette si cercano come parole intere, senza badare alle maiuscole; possono
  anche cominciare o finire con un simbolo (`c++`, `#urgente`, `(riservato)`, `€`).
- `keep_last` conta per indirizzo e **a parte per ricevuti e inviati**: con
  `"report@fornitore.example" = 5` restano gli ultimi 5 report ricevuti e le ultime 5
  risposte inviate. Così qualche risposta recente non fa cestinare tutta la posta
  ricevuta. Su `*@dominio` conta per ogni singolo indirizzo del dominio.
- Contano il mittente per la posta ricevuta (tutti gli indirizzi del From, se sono più
  d'uno) e i destinatari per quella inviata (il tuo indirizzo non conta). Basta **un**
  corrispondente in lista bianca perché il messaggio resti; le altre regole decidono solo
  se **tutti** i corrispondenti ne hanno una e tutte dicono di cestinarlo. Se una regola
  dice "non ancora" (es. `delete_after_days = 730` per un messaggio di un anno), vince
  anche sulla regola base.
  Se il tuo indirizzo è in lista bianca e scrivi a te stesso e a un destinatario
  in lista rossa, la copia ricevuta resta in INBOX perché sei il mittente.
  Solo la copia in Inviata va nel Cestino, salvo stella e parole protette.
  Per definire regole specifiche di un account devi indicare anche `user` nell'account.
- `[account.NOME.rules]` completa `[rules]`: numeri e `protected_keywords` sostituiscono
  quelli globali, liste e tabelle si sommano. Per lo stesso indirizzo vince l'account,
  anche se lo sposta in un'altra lista (es. dalla lista bianca globale alla sua lista
  rossa). `protected_keywords` vuoto è rifiutato: la stella resterebbe l'unica protezione.
- `plan` raggruppa per **dominio** (domini aziendali) o per **indirizzo** (Gmail, Libero,
  Outlook e gli altri provider generici), dal gruppo che libera più spazio. Un messaggio
  inviato a più persone va nel gruppo del primo destinatario aziendale (To, poi Cc), non
  in quello di un Gmail in copia. Mostra anche quanti messaggi sono protetti e quanti in
  lista bianca. Non ha `--yes`: non modifica mai nulla.
- `plan` e `trash` leggono il file **anche** se `--host`, `--user` e `--to` sono tutti
  dati (per le regole), e un file illeggibile li ferma: una lista bianca ignorata farebbe
  proporre proprio i messaggi da tenere.
- Le regole di un account valgono **solo sulla sua casella**, cioè con il suo host e il
  suo utente (senza badare a maiuscole, spazi e al punto finale dell'host):
  - con `--account NOME` basta lo stesso utente (l'host può essere un alias, es.
    `imap.zoho.eu` per `imappro.zoho.eu`); un `--user` diverso è un errore;
  - senza `--account`, se la casella è quella dell'account predefinito (o dell'unico)
    valgono le sue regole; altrimenti quelle dell'account del file con lo stesso host e
    utente; se non c'è, solo `[rules]`. Così `--user altro@ditta.it` non si porta dietro
    la lista rossa dell'account predefinito;
  - non c'è mai un ripiego silenzioso: se l'utente è quello di un account con regole ma
    l'host è scritto diversamente, oppure se due account hanno la stessa casella e
    regole, Purgio si ferma e dice cosa fare (di solito aggiungere `--account`).

## Tornare indietro: `purgio runs`, `undo`, `restore`

```sh
# elenco delle esecuzioni di «trash»: data, messaggi, spazio liberato, se annullata
uv run purgio runs --host imappro.zoho.eu --user tu@example.com --to /mnt/nas/posta

# riporta dal Cestino alle cartelle d'origine i messaggi di un'esecuzione
uv run purgio undo 20261204-101500 --host imappro.zoho.eu --user tu@example.com \
    --to /mnt/nas/posta          # anteprima; aggiungi --yes per procedere

# il Cestino è già stato svuotato: ricarica i messaggi dal backup
uv run purgio restore --run 20261204-101500 --host … --user … --to /mnt/nas/posta --yes
# oppure singoli file dell'archivio (con --folder anche .eml fuori dall'indice)
uv run purgio restore /mnt/nas/posta/…/2024-05-06_070809_ab12….eml --host … --user … \
    --to /mnt/nas/posta --yes
```

- `runs` legge solo l'indice locale e non si collega al server.
- `undo` cerca ogni messaggio nel Cestino per **Message-ID e dimensione** e lo sposta
  con lo stesso percorso di `trash`: MOVE, oppure COPY + `UID EXPUNGE` se il server ha
  UIDPLUS, controllo dell'UIDVALIDITY del Cestino (se cambia tra la ricerca e lo
  spostamento si ferma: basta rilanciarlo). Se il server non ha né MOVE né UIDPLUS non
  tocca nulla e suggerisce `restore`. I messaggi senza Message-ID (o con un Message-ID
  non ASCII) o non più nel Cestino vengono segnalati: si recuperano con `restore --run`.
  Se la cartella d'origine non esiste più, i suoi messaggi restano nel Cestino e viene
  segnalato; gli altri vengono riportati.
- `restore` rimette i `.eml` con APPEND, conservando la data di ricezione (INTERNALDATE)
  e i flag (letto, risposto, stella…). Prima riverifica lo SHA-256 del file. I flag
  sono quelli del momento del **backup**, non del `trash`: un messaggio salvato tempo
  prima e letto dopo torna non letto. I flag vengono salvati nell'indice solo dai backup
  fatti con questa versione in poi: i messaggi salvati prima tornano senza flag (cioè
  non letti).
  Se il server rifiuta un messaggio (quota, cartella inesistente) lo segnala e prosegue.
- **Controllo dei duplicati**. Entrambi i comandi saltano gli spostamenti già
  ripristinati e registrati nella tabella `restores`.
  `undo` conta le copie già presenti per Message-ID e dimensione e riporta dal
  Cestino quelle mancanti. `restore` cerca per Message-ID e confronta lo SHA-256
  di ogni candidato con il backup, anche a parità di dimensione. Scarica i candidati
  uno alla volta in sola lettura. Se la verifica fallisce, segnala il problema e
  salta il gruppo. Per più copie identiche carica una sola copia se manca.
- Anche `undo` e `restore` senza `--yes` mostrano solo un'anteprima.



Serve [uv](https://docs.astral.sh/uv/).

```sh
git clone git@github.com:Magneticdud/Purgio.git
cd Purgio
uv sync
uv run purgio scan --host imap.zoho.eu --user tu@example.com
```

### File di configurazione

Per non ripetere `--host --user --to` a ogni comando, crea
`~/.config/purgio/config.toml` (su altri sistemi la cartella è quella di
[platformdirs](https://pypi.org/project/platformdirs/); puoi sceglierne un'altra con
`--config` o con la variabile `PURGIO_CONFIG`):

```toml
default_account = "lavoro"      # facoltativo se l'account è uno solo

[account.lavoro]
host = "imappro.zoho.eu"
user = "tu@example.com"
archive = "/mnt/nas/posta"      # equivale a --to
port = 993                      # facoltativo

[account.casa]
host = "imap.example.org"
user = "io@example.org"
archive = "/mnt/nas/casa"
```

- `--account NOME` sceglie l'account. Senza, vale `default_account`, oppure l'unico
  account del file; con più account e nessun predefinito Purgio si ferma e chiede quale.
- Le opzioni da riga di comando **vincono sempre** sul file (`--account lavoro --to /altra`
  usa host e utente di «lavoro» ma l'archivio indicato). Se `--host`, `--user` e `--to`
  sono tutte date, il file non viene nemmeno letto, tranne da `plan` e `trash` che ci
  cercano le regole (se trovano l'account di quella casella e manca `--port`, usano la
  sua porta).
- Un `archive` relativo vale rispetto alla cartella del file di configurazione; `~` è
  espanso.
- **La password non va nel file**: resta nel portachiavi (`--save-password`) o in
  `PURGIO_PASSWORD`. Una chiave `password` nel file è rifiutata con un errore.
- Le sezioni `[rules]` e `[account.NOME.rules]` contengono le regole di pulizia (vedi
  [Regole](#regole-e-anteprima-purgio-plan)).

Con il file, gli esempi più sopra si riducono a `purgio backup`, `purgio runs --account casa`.

Opzioni utili: `--months 12`, `--top 50`, `--no-sent`, `--save-password` (salva la
password nel portachiavi di sistema). In alternativa la password può essere passata con la
variabile d'ambiente `PURGIO_PASSWORD`.

### Zoho Mail

- Attiva l'accesso IMAP in *Impostazioni → Posta → POP/IMAP*.
- Server: `imap.zoho.eu` (account europei), `imap.zoho.com` (resto del mondo);
  per gli account con dominio personalizzato/aziendali `imappro.zoho.eu` / `imappro.zoho.com`.
- Con l'autenticazione a due fattori serve una **password specifica per applicazione**
  (*Sicurezza → Password specifiche per app*).
- Su Zoho il Cestino non conta nella quota, quindi spostare lì i messaggi libera spazio
  subito.

## Sviluppo

```sh
uv run pytest
uv run ruff check
uv run ruff format
```

Struttura:

```
src/purgio/
  core/      backend di posta (IMAP), modelli, analisi, backup, regole, pulizia e
             ripristino; nessuna dipendenza dalla GUI
  cli.py     riga di comando
  gui/       interfaccia PySide6 (da fare)
```

## Test

```sh
uv run pytest
```

I test di integrazione (`tests/test_integration.py`: scan → backup → trash → undo, con e
senza MOVE, UIDVALIDITY cambiato, messaggio cancellato tra scan e FETCH del backup, restore,
regole con lista bianca/rossa e protezioni) girano
contro un server IMAP vero e **vengono saltati se non risponde**. In CI è un service
container [GreenMail](https://greenmail-mail-test.github.io/greenmail/). In locale:

```sh
docker run --rm -p 3143:3143 \
    -e GREENMAIL_OPTS='-Dgreenmail.setup.test.imap -Dgreenmail.hostname=0.0.0.0 -Dgreenmail.users=purgio:secret@localhost' \
    greenmail/standalone:2.1.3
uv run pytest -m integration -v     # solo quelli di integrazione
uv run pytest -m "not integration"  # tutto il resto
```

Server, porta e credenziali si cambiano con `PURGIO_TEST_IMAP_HOST`, `_PORT`, `_USER`,
`_PASSWORD`, `_SSL`. **I test svuotano INBOX, Sent e Trash** della casella di prova: non
puntarli mai a una casella vera. Due protezioni: un host non di loopback viene rifiutato
salvo `PURGIO_TEST_IMAP_ALLOW_REMOTE=1`, e se una di quelle cartelle contiene messaggi il
cui Message-ID non finisce in `@purgio.test` i test falliscono senza cancellare nulla. Con `PURGIO_TEST_IMAP_REQUIRED=1` (impostato in CI) un
server mancante fa fallire i test invece di saltarli.
