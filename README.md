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
- Le cartelle di archivio e tutte le altre cartelle **non vengono mai toccate** (a parte la
  creazione di `Archivio/<ANNO>` quando archivi un messaggio).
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
   - (in seguito) "archivia sempre", "tieni solo le ultime N", "elimina dopo X giorni",
     disiscrizione tramite `List-Unsubscribe`.
5. Le azioni si accumulano in una coda e vengono applicate solo dopo la tua conferma, e
   vengono registrate così da poterle annullare.

Le regole sono salvate solo in locale.

## Stato

In sviluppo. Oggi ci sono due comandi, **entrambi in sola lettura** sulla casella (le
cartelle vengono aperte in modalità readonly e il flag "letto" non cambia):

- `purgio scan`: classifica dei messaggi e dei corrispondenti più ingombranti;
- `purgio backup`: copia completa di INBOX e Inviata in una cartella locale o di rete;
- `purgio trash`: sposta nel Cestino i messaggi vecchi e pesanti (questo **modifica** la
  casella, vedi sotto).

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

- Sceglie i messaggi più pesanti tra quelli più vecchi di N giorni, fino al target.
- Restano sempre al loro posto i messaggi con la stella e quelli con parole come
  fattura, contratto, preventivo, ordine, PEC, ricevuta, bonifico, F24, DDT nell'oggetto.
- Con `--yes`: prima salva i messaggi nell'archivio, poi **riverifica l'hash di ogni
  copia** e sposta nel Cestino solo quelli verificati. Se l'UIDVALIDITY della cartella è
  cambiato si ferma.
- Ogni spostamento viene registrato nell'indice locale (tabella `moves`), per poterlo
  annullare.



Serve [uv](https://docs.astral.sh/uv/).

```sh
git clone git@github.com:Magneticdud/Purgio.git
cd Purgio
uv sync
uv run purgio scan --host imap.zoho.eu --user tu@example.com
```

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
  core/      backend di posta (IMAP), modelli, analisi, backup; nessuna dipendenza dalla GUI
  cli.py     riga di comando
  gui/       interfaccia PySide6 (da fare)
```
