# Importing Zotero annotations into Readwise

This guide shows how to send PDF annotations from `zotcli annotations` to
[Readwise](https://readwise.io) using the official `readwise` CLI.

## 1. Install and log in to the Readwise CLI

```sh
brew install readwise-cli    # tested with readwise-cli 0.5.11
readwise login                # OAuth in the browser
# or, for scripts/CI:
readwise login-with-token <token>   # token from https://readwise.io/access_token
```

Run `readwise --help` to list every command. Add `--json` to any command to get
machine-readable output.

## 2. Find the item

```sh
uv run zotcli query "reinforcement learning"
# [XGAJ2QQJ] Zhao: Mathematical Foundations of Reinforcement Learning (2025)
```

The key in brackets (`XGAJ2QQJ`) is the item ID. Write down the title and author
as well. Zotero's summary only shows the author's surname, so check the full
name in Zotero itself.

## 3. Export the annotations as JSON

```sh
uv run zotcli annotations -f json XGAJ2QQJ > /tmp/anns.json
```

Each entry looks like this:

```json
{
  "key": "9H6ZYSFJ",
  "type": "highlight",
  "page": "17",
  "text": "for any value of γ.",
  "comment": "optional note",
  "color": "#ffd400",
  "attachment": "...",
  "sort_index": "..."
}
```

To export only some colors, add `-c yellow` (you can repeat it, e.g. `-c yellow -c blue`).

## 4. Convert to the Readwise highlight format

`readwise readwise-create-highlights` takes a JSON list of highlight objects
through `--highlights`. These are the fields used here:

| Readwise field  | Source                                     |
|-----------------|--------------------------------------------|
| `text`          | annotation `text`                          |
| `note`          | annotation `comment` (if any)              |
| `title`         | the Zotero item title                      |
| `author`        | the Zotero item author(s)                  |
| `category`      | `books` (or `articles` for papers)         |
| `source_type`   | any identifier, e.g. `zotero`              |
| `location`      | page number (integer)                      |
| `location_type` | `page`                                     |

```sh
TITLE="Mathematical Foundations of Reinforcement Learning" \
AUTHOR="Shiyu Zhao" \
python3 - <<'EOF'
import json, os
anns = json.load(open("/tmp/anns.json"))
out = []
for a in anns:
    if not a.get("text"):
        continue  # skip image/ink annotations without text
    h = {
        "text": a["text"].strip(),
        "title": os.environ["TITLE"],
        "author": os.environ["AUTHOR"],
        "category": "books",
        "source_type": "zotero",
    }
    if a.get("page", "").isdigit():
        h["location"] = int(a["page"])
        h["location_type"] = "page"
    if a.get("comment"):
        h["note"] = a["comment"].strip()
    out.append(h)
json.dump(out, open("/tmp/readwise.json", "w"), ensure_ascii=False)
print(f"{len(out)} highlights prepared")
EOF
```

## 5. Send to Readwise

```sh
readwise --json readwise-create-highlights --highlights "$(cat /tmp/readwise.json)"
```

The response lists the book that Readwise created or reused, with
`num_highlights` and the IDs of the highlights it changed:

```json
[{"id": 65971154, "title": "Mathematical Foundations of Reinforcement Learning",
  "author": "Shiyu Zhao", "category": "books", "source": "zotero",
  "num_highlights": 14, "modified_highlights": [ ... ]}]
```

## Notes

- **Re-running is safe.** Readwise skips duplicates with the same
  title, author, text and source URL. After you add new annotations in
  Zotero, run steps 3–5 again and only the new ones are added.
- **Keep title and author the same every time.** Readwise picks the book by the
  title/author combination, so a different spelling creates a second book.
- **Colors are dropped.** Readwise has no highlight colors. To keep that
  information, put the highlights in tags instead, e.g. with
  `readwise readwise-update-highlight`, or export one color at a time with
  `-c <color>`.
- **Long batches.** The whole list goes in a single shell argument. If you have
  hundreds of annotations and the argument gets too long, split
  `/tmp/readwise.json` into smaller chunks.

## Other useful commands

```sh
readwise readwise-search-highlights --help    # search existing highlights
readwise readwise-list-highlights --help      # list newest highlights
readwise readwise-update-highlight --help     # edit text/note, add/remove tags
readwise readwise-delete-highlight --help     # delete a highlight
```
