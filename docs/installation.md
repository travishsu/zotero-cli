# Installation

`zotcli` is a Python package (Python ≥ 3.9) managed with
[uv](https://docs.astral.sh/uv/). It also needs [pandoc](https://pandoc.org) to
convert notes between Zotero's HTML and your editing format.

## 1. Requirements

### uv

uv installs Python and manages the project's dependencies, so you don't need a
system Python.

```sh
# macOS
brew install uv

# macOS / Linux (standalone installer)
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Check it:

```sh
uv --version
```

### pandoc

The Python dependency `pypandoc` is only a wrapper. You also need the `pandoc`
binary itself on your `PATH`.

```sh
# macOS
brew install pandoc

# Debian / Ubuntu
sudo apt install pandoc
```

Check it:

```sh
pandoc --version
```

These commands need pandoc:

| Command                          | Needs pandoc |
|----------------------------------|--------------|
| `configure`                      | yes (lists note formats) |
| `add-note`, `edit-note`, `export-note` | yes    |
| `query`, `read`, `annotations`, `sync` | no     |

### Zotero (optional, for the local backend)

With the local backend, zotcli reads `zotero.sqlite` from your Zotero data
directory (`~/Zotero` by default), so Zotero desktop must be installed and have
synced your library at least once. With the Web API backend, you only need a
Zotero account.

## 2. Install zotcli

> The local database backend and the `annotations` command are only in this
> fork, not in the `zotero-cli` release on PyPI. Install from the repository.

### Option A: global tool (recommended)

This installs `zotcli` into its own isolated environment and puts it on your
`PATH`:

```sh
uv tool install git+https://github.com/travishsu/zotero-cli.git
zotcli --help
```

To upgrade later:

```sh
uv tool upgrade zotero-cli
```

If `zotcli` isn't found, run `uv tool update-shell` and restart your shell.

### Option B: from a clone (for development)

```sh
git clone https://github.com/travishsu/zotero-cli.git
cd zotero-cli
uv run zotcli --help      # creates .venv and installs dependencies on first run
```

`uv run` rebuilds the package whenever `pyproject.toml` or any
`zotero_cli/**/*.py` file changes, so your edits take effect right away.

To install the clone as a global tool that picks up your local edits:

```sh
uv tool install --editable .
```

### Option C: run without installing

```sh
uvx --from git+https://github.com/travishsu/zotero-cli.git zotcli --help
```

## 3. Configure

```sh
zotcli configure
```

The interactive setup asks:

1. **Backend**: choose one:
   - `local`: reads the Zotero data directory directly. Works offline, no API
     key. It detects the linked attachment base directory from your Zotero
     profile, or asks you for it.
   - `web`: uses the Zotero Web API. It can generate an API key for you through
     OAuth, or you can paste an existing key and library ID from
     <https://www.zotero.org/settings/keys>. Then you pick how to open
     attachments: local storage, Zotero file cloud, or WebDAV.
2. **Note format**: any pandoc format; `markdown` is the default.

Then it builds the local search index. The settings are saved to
`~/.config/zotcli/config.ini`. You can edit that file directly, for example:

```ini
[zotcli]
backend = local
data_dir = ~/Zotero
note_format = markdown
# base_attachment_dir = ~/Documents/Papers
```

Note that `add-note` and `edit-note` always go through the Web API, even with
the local backend, so add `api_key` and `library_id` if you want to write
notes.

## 4. Verify

```sh
zotcli query "some title words"
zotcli annotations <ITEM_ID>
```

To choose the editor that `add-note` and `edit-note` open, set `VISUAL`:

```sh
export VISUAL=nvim
```

## Troubleshooting

- **`OSError: No pandoc was found`**: pandoc isn't installed or isn't on your
  `PATH`. Install it (see above) and check with `pandoc --version`.
- **`No zotero.sqlite found in that directory!`**: point `data_dir` to the
  folder shown in Zotero → Settings → Advanced → Files and Folders → *Data
  Directory Location*.
- **`zotcli: command not found` after `uv tool install`**: run
  `uv tool update-shell` and open a new terminal.

See [readwise-import.md](readwise-import.md) for sending annotations to
Readwise.
