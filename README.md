# Harnh3x

A AI harness: an OpenAI-compatible chat loop with tools confined to one workspace. Each session gets its own directory under `~/.harnh3x/workspaces/`, a `transcript.json` you can resume, and a JSONL `session.log`. `--coding PATH` grants that same access to one extra folder and starts a coding session there, while the session directory stays put. Facts saved with the memory skill live in `~/.harnh3x/memory.md`, shared by every session.

On a terminal it runs a Textual interface. Piped input and `--answer-only` stay plain stdout.

## Install

Releases are cut from conventional commits on `main`. Install one with pipx:

```bash
pipx install "git+https://github.com/h3xitsec/harnh3x.git@vX.Y.Z"
```

Omit the tag to track the default branch:

```bash
pipx install "git+https://github.com/h3xitsec/harnh3x.git"
```

## Requirements

- Python 3.14
- [Poetry](https://python-poetry.org/)
- An OpenAI-compatible chat API (OpenAI, Ollama, or another server that speaks the same protocol), or Claude via the Anthropic Messages API
- macOS or Linux, if you want the agent to run shell commands or Python. macOS uses Seatbelt. Linux (x86_64 or aarch64) uses Landlock and seccomp when the kernel's Landlock ABI is 3 or newer, which is Linux 6.2 or later. Those tools refuse to start when the sandbox cannot be applied.

## Setup

```bash
poetry install
```

The client reads `~/.config/harnh3x/harnh3x.yaml`, or `$XDG_CONFIG_HOME/harnh3x/harnh3x.yaml` when that variable is set. A missing file changes nothing, and the process does not create it. [`harnh3x.yaml.example`](harnh3x.yaml.example) lists every setting. If an old `harnh3x.conf` is still there and the YAML file is not, startup exits and tells you to move the settings.

Each model server is a named entry under `providers`. `type` is `openai` (any OpenAI-compatible chat API: OpenAI, Ollama, LiteLLM, and so on), `azure` (Azure OpenAI/Foundry over the OpenAI-compatible API), or `anthropic` (Claude's Messages API), and it picks the request format. `openai` and `azure` entries need `api_url` and `api_key`. An `anthropic` entry needs `api_key`; its `api_url` defaults to `https://api.anthropic.com`. Provider names use lowercase letters, digits, and hyphens.

```yaml
providers:
  ollama:
    type: openai
    api_url: http://127.0.0.1:11434/v1
    api_key: ollama
  litellm:
    type: openai
    api_url: http://localhost:4000/v1
    api_key: sk-...
  claude:
    type: anthropic
    api_key: sk-ant-...
  azure:
    type: azure
    # Prefer setting only the Foundry resource name; URL is inferred.
    resource: your-resource
    # Or, equivalently:
    # api_url: your-resource  # also infers https://your-resource.openai.azure.com/openai/v1
    # Or the full URL if you prefer:
    # api_url: https://your-resource.openai.azure.com/openai/v1
    api_key: ...
model: ollama/qwen3.5-128k
```

`models` is optional. When it is set, the picker and startup use that list, in that order, and never query the provider's `/models` endpoint.

Azure AI Foundry: when `type: azure` (or when `api_url` is an Azure OpenAI resource such as `https://your-resource.openai.azure.com/openai/v1`) and `models` is not set, Harnh3x automatically lists your **deployed** models by calling the resource's deployments inventory, not the generic `/models` catalog. This returns only names you can use for inference on that resource.

`model` is the default model. `provider/model` names the provider when the first segment matches a configured provider name; otherwise the whole value is a model id (so `hf.co/unsloth/...` stays one id), and startup uses the first provider, in file order, whose model list contains it. The model picker lists every provider's models in its own section, so you can switch providers without editing this file.

An entry with no `type`, or a `type` other than `openai` or `anthropic`, is skipped. Startup continues, and the reason shows in the red `⚠ N` badge of the status bar (and on stderr outside the full-screen view). A missing `api_url` or `api_key` stops startup with the entry's name. Startup also exits when no provider is configured.

`openai_api_key`, `openai_api_url`, `anthropic_api_key`, and `provider` are no longer read. Startup exits when one of them is in the file; move those values into `providers`. The `OPENAI_API_KEY`, `OPENAI_BASE_URL`, and `ANTHROPIC_API_KEY` environment variables are ignored.

`#` comments are ignored. The scalar settings can also be set with environment variables, which override the file when they are non-empty, for example `HARNH3X_MODEL=ollama/qwen3.5-128k`. Environment variables do not override `providers`.

`python-dotenv` loads a `.env` from the working directory when the process starts, without overriding variables that are already set. Do not commit that file. `--model` overrides the model.

`max_tokens` (default 8192) is sent on every completion with either type of provider, including compaction; an OpenAI-compatible server that rejects the parameter is called again with `max_completion_tokens`.

`context_limit` sets the window used for compaction with every provider. When it is unset, Claude uses 200000 and an OpenAI-compatible server is asked through Ollama's `/api/show`; a server without that endpoint leaves the limit unknown and compaction off until `context_limit` is set.

Other tunables use the same file: `max_turns`, `subagent_max_turns`, `compact_at`, `max_tool_result`, `fetch_timeout`, `fetch_max_bytes`, `fetch_max_redirects`, `search_max_results`, `feed_max_items`, `shell_timeout`, `shell_max_timeout`, `shell_max_output`, `list_files_max`, `search_files_max`, `pdf_max_pages`, `preview_rows`, `wikipedia_lang`, and `base_dir`. Each one also accepts `HARNH3X_` plus that name in uppercase, such as `HARNH3X_MAX_TURNS`. `shell_max_output` (default 1000000 bytes) kills a shell or Python command whose combined output passes that size and says so in the result. Startup exits with the setting's name when a count or limit is not a positive integer, when `fetch_max_redirects` is negative, when `compact_at` is not above 0 and at most 1, or when `shell_max_timeout` is below `shell_timeout`. `base_dir` defaults to `~/.harnh3x`: sessions are created under `workspaces/` inside it, and `memory.md` sits next to that directory. `HARNH3X_CONFIG` points at a different file; an empty value skips the file.

MCP servers live in the same file under `mcp`. A stdio entry needs `command` and may set `args`, `env`, `timeout`, `description`, `instructions`, `include`, and `exclude`. A remote entry needs `url` instead of `command`, so a hosted server does not need Node or `mcp-remote`. `url` is `http` or `https` with a host and no userinfo. It may set `headers`, `transport`, and `oauth`, plus the same timeout, description, instructions, include, and exclude. `transport` is `http-first` (try Streamable HTTP, then legacy SSE after a 404 or 405), `sse-first`, `http-only`, or `sse-only`. `headers` are sent to that server; `${VAR}` expands from the environment and an unset name fails startup. Omit `oauth`, or set it to `true`, and a 401 opens a browser for the MCP OAuth sign-in. Tokens and a dynamic client registration are stored under `~/.harnh3x/mcp-auth` (mode 0600). `oauth: false`, or an `Authorization` header, skips that sign-in. `description` is the skill's menu line; without it, the menu uses the description or instructions the server sends, or else its name, version, and tool list. `instructions` is your own usage notes for that server; when the skill loads, they come after `description` and before the instructions the server sends. Harnh3x does not install a stdio server binary. That child is started from `command` when a session starts, with a minimal environment plus the `env` block, and it is not wrapped in the kernel sandbox. A remote entry does not start a child. A server that fails to start, or whose tool names collide with a built-in tool, is left out of the menu with a warning. `unload_skill` drops the tools from the next turn and leaves a stdio process running. A new session or quitting the process stops it.

```yaml
mcp:
  caido:
    command: caido-mcp-server
    args: [serve]
    env:
      CAIDO_URL: http://127.0.0.1:8080
      CAIDO_ACCESS_TOKEN: "..."
```

Install [caido-mcp-server](https://github.com/c0tton-fluff/caido-mcp-server) yourself and put the local Caido access token in `env`. Leave `CAIDO_ALLOW_SENSITIVE_HEADERS` unset unless you need real credential headers in tool output. Another server is another key under `mcp`. Environment variables do not override this block. An MCP skill is omitted when an `http` or `https` URL in its `env`, or a remote entry's `url`, is not accepting connections.

```yaml
mcp:
  github:
    url: https://api.githubcopilot.com/mcp/
  sentry:
    url: https://mcp.sentry.dev/mcp
    headers:
      Authorization: Bearer ${SENTRY_TOKEN}
    oauth: false
```

The built-in model is `qwen3.5-128k` when nothing else sets it.

## Usage

From the repo root:

```bash
poetry run harnh3x
```

That starts an interactive session. Omit a query to keep talking; pass one to run a single turn and exit.

```bash
poetry run harnh3x "Summarize the CSV in this workspace"
poetry run harnh3x --answer-only "What is 17 * 43?"
poetry run harnh3x --model gpt-4.1 "List the files here"
poetry run harnh3x --model
poetry run harnh3x --yolo
poetry run harnh3x --coding ~/Github/my-project
poetry run harnh3x --debug
```

`--model` with a name selects that model; `--model litellm/gpt-4.1` also names the provider. `--model` alone lists the models of every configured provider, one section per provider: a Textual picker on a tty, a numbered prompt otherwise. A provider whose list cannot be fetched shows its error in its section. Escape closes the Textual picker and exits. When the configured default is not listed, startup uses the same chooser and says which provider it is missing from. An explicit name is used as given: a bare name goes to the first provider that lists it, or the first provider. When no provider's list can be fetched, the configured default stays in place. The chosen provider is stored in `transcript.json` and restored by `/resume`. A transcript from before providers uses the first configured provider. A provider that is no longer configured stops the resume.

`--coding PATH` grants sandboxed read, write, and shell access to an existing directory and starts a coding session there. The path is expanded and must not be `/` or overlap the session workspace. Relative tool paths and the shell working directory use that folder. Absolute paths may also use the session workspace. Downloads, plans, and the transcript stay in the session directory. The system prompt is a coding agent: read the project before changing it, load the coding skill before editing source, make the smallest change, and confirm the paths. The path and the coding flag are stored in `transcript.json` and restored by `/resume`. A new session in the same process (Ctrl+N) keeps them. A resumed transcript with no `coding` value clears it. Plain output and the header print `Project:` and `Coding` on the next line.

Cursor rules in `<project>/.cursor/rules/**/*.mdc` load only in a coding session. Rules with `alwaysApply: true` are in the system prompt. Other rules are listed there by description. A rule with `globs` is appended once, the first time a file tool uses a matching project path. A rule with only a description is read from that file when the description matches the task.

`--yolo` turns off the kernel sandbox for that process (Seatbelt on macOS, Landlock and seccomp on Linux). The header’s first line is `YOLO — sandbox off` in bright yellow, and plain output prints the same warning before the workspace. The agent can read any file and run any command, including `sudo`. Writes, edits, deletes, and moves through the file tools still stay in the workspace, or in the project when `--coding` names a directory. `--answer-only` does not print the warning.

`--debug` shows the system prompt once at the start of the session, and again only when that prompt changes, plus the rest of each completion request. The panels match thinking and tool boxes and use cyan. Each one keeps the last three lines until you click it. Plain output prints the same blocks in cyan. The header and plain output print `Debug` on the line after `Coding`. The flag is not stored in the transcript. Ctrl+N and `/resume` keep it. `--answer-only` hides the panels. The compaction summary call is not shown.

A new session prints its workspace path. Files the agent writes, downloads, and notes all stay in that directory unless `--coding` names a directory.

### Interactive session

Enter submits. Shift+Enter inserts a newline.

| Key | Action |
| --- | --- |
| Ctrl+N | New session in a new workspace |
| Ctrl+Q | Quit and stop the running request |

| Command | Action |
| --- | --- |
| `/help` | Commands and hotkeys. Escape closes the box. |
| `/resume` | List past sessions and restore one |
| `/compact` | Summarize older turns now |
| `/export PATH` | Write one response, or every response, to that markdown file. Icons at the bottom right of a response copy it or write it to a markdown file. |
| `/exit` | Quit and stop the running request |

The header title is Harnh3x, then the workspace, the project when one is set, and Coding when the session is a coding session. The composer is a tall box, clear until it is focused, with a `❯` that becomes `☰` once the draft has a newline. It grows with the draft, then scrolls so the cursor stays in view. A sent message renders as Markdown under a You label. A mermaid fence in a user message or an agent answer is drawn as a Unicode diagram fitted to the width, a diagram that cannot be drawn stays a highlighted fence, and a click switches between the drawing and the source. The status bar under the composer, with a blank row between them, is a row of colored badges. On the left are the model, the context the last completion used against the model's limit (for example `ctx 5k/262k 2%`, yellow near the compaction point and red at or past it), `YOLO` with `--yolo`, and `DEBUG` with `--debug`. On the right are the built-in skills, with `+N` for the [custom skills](#custom-skills) (`skills 12+1`), the tools, the MCP servers and their tools when any are connected (`mcp 1 · 67 tools`), a red `⚠ N` badge when a provider entry was skipped or an MCP server or custom skill is unavailable, and the package version. With more than one provider, the model badge reads `provider/model`. Click the skills or tools badge to see which skills are loaded and which are not, with the tools each one provides. Click the model badge to switch to another model; the list has one section per provider, and typing filters by model or provider name. The conversation continues with that model, and its context limit is looked up again. Switching to another provider drops the earlier turns' provider-specific replay data (Claude thinking signatures and Responses API items) and keeps their reasoning text. Escape, or a click outside the box, closes any of these boxes. On a narrow terminal the least important badges are dropped first: the version, then the skill and tool counts, then MCP, then `DEBUG`, then the context. YOLO and the warning badge are dropped last. YOLO stays for a new session or a resumed transcript. Tool calls for a turn share one box, which keeps the last three lines until you click it. Each model completion is labeled `Turn N`, starting at 1, with a line under the label. The thinking box keeps the last three lines until you click it. With `--debug`, the first completion adds a cyan System box, and a later completion adds another only when the prompt changed. Every completion adds a cyan Request box. Both collapse the same way. Ctrl+H hides those, the turn headings, and the thinking, tool, and compaction boxes. When the history is compacted, the transcript shows a compaction note and then the answer as Markdown.

One-shot on a tty, when the model returned reasoning, waits for Enter before the process exits.

Without a tty (piped input, or `--answer-only`), the same commands work as plain lines. `/help` does not list hotkeys.

## What a turn does

Nothing is loaded at the start. The system prompt names the date, the OS, a one-line listing of the workspace, and any saved memory keys, then a menu of skills. The model calls `load_skill` before it can use that skill's tools, and can keep several skills loaded. `unload_skill` drops one. Only the loaded tools, plus those two, are sent on the next completion.

Tool paths stay inside the session workspace, plus the directory `--coding` names when one is granted. Shell and Python run with `shell=False`, a short allowlist of environment variables, and a kernel sandbox that can read and write only that workspace and the project (plus the OS and Python runtime). macOS applies a Seatbelt profile. Linux applies Landlock and seccomp on x86_64 or aarch64 with Landlock ABI 3 or newer, and does not start the command on any other machine or kernel. `HOME` and the temp directory stay on the session workspace. Network is denied for those processes. `rm`, `mv`, `chmod`, and `sudo` are rejected before the process starts. `--yolo` skips that sandbox and those command checks, and lets read tools open any path. Pipes and redirects stay blocked. File mutation tools stay in the workspace or the project.

Web and API tools run in the parent process. They accept only public `http` and `https` URLs, follow redirects with the same check, and cap body size and time.

When context use reaches half the model's limit, older turns are summarized into one note. The system prompt, the current user message, and the latest unanswered tool result or finished answer stay put. `/compact` forces that summary.

An interactive session that uses up `max_turns` asks before stopping, and each yes grants another window of that many completions. Declining, or a run that is not interactive, ends with `Max turns reached.`

`~/.harnh3x/` (or `base_dir`) holds:

| Path | Role |
| --- | --- |
| `memory.md` | Facts saved with the memory skill, shared across sessions. Keys are listed in the system prompt. |
| `workspaces/<id>/` | One directory per session. |

Each session directory holds:

| File | Role |
| --- | --- |
| `transcript.json` | Model, messages, loaded skills, the project path when one is granted, and the last token count. Replaced atomically. |
| `session.log` | One JSON object per line: model turns, tool calls, tool results, and compactions. |
| `plan.md` | Checklist for multi-step work. |

`/resume` lists workspaces that have a user message in the transcript, newest first.

## Skills

| Skill | What it covers |
| --- | --- |
| `file-ops` | Read, write, edit, append, delete, move, list, and search files |
| `shell` | One allowlisted command in the workspace |
| `python` | A short snippet to compute an answer, without saving a file |
| `coding` | Write or edit a source file and run a `.py` script |
| `research` | Web search, fetch and read pages, parse saved HTML, read a feed |
| `reference` | Wikipedia search and summaries |
| `http` | Send HTTP requests and call JSON endpoints |
| `documents` | PDF and Word files in the workspace |
| `data` | CSV and JSON shape, columns, and a short preview |
| `memory` | Remember and recall facts in the shared `memory.md` |
| `tasks` | Write, update, and show a plan in `plan.md` |
| `hardware-diagnosis` | Inventory and diagnose this Linux or macOS host |

Each skill's `SKILL.md` has YAML frontmatter (`name`, `description`, and optional `allowed-tools`) and freeform instructions that are returned when that skill is loaded. The skill name is the folder that contains `SKILL.md`, under `src/harnh3x/skills/<name>/` or `src/harnh3x/skills/<category>/<name>/`.

## Subagents

`task` is always available, next to `load_skill` and `unload_skill`. It is not a skill and it is not a name a skill can list in `allowed-tools`. Call it with `description`, `prompt`, and `subagent_type`. The subagent does not see the conversation, so `prompt` has to carry the question and any paths.

`explore` is read-only. It finds files with `glob`, searches with `grep`, lists a directory with `list_files`, outlines Python with `outline_python`, and reads with `read_file`. It cannot modify files or start another subagent. Use it for a broad codebase question. For one known file or one symbol, call `glob`, `grep`, or `read_file` yourself. The tool result is its final answer. In the transcript, that child's thinking and tool calls stay in their own box, titled with `explore` and the description, instead of mixing with the parent's. The box keeps the last three lines until a click expands it. Its border and title, and the boxes inside it, are purple, and the box is indented from the left. Tool boxes are green. The transcript uses the Dracula palette. It stops after `subagent_max_turns` (default 12) without asking to continue. Several `task` calls in one turn run one after another. Its log lines in `session.log` include `"subagent": "explore"`.

## Tools

These are the built-in tool names a skill can list in `allowed-tools`. Paths, shell commands, and HTTP hosts follow the sandbox rules above, whichever skill a tool is loaded through.

| Tool | Built-in skills | What it does |
| --- | --- | --- |
| `read_file` | file-ops, coding, documents, research, hardware-diagnosis | Read a text file, paged by line |
| `write_file` | file-ops, coding | Write a file, creating parent directories and replacing existing content |
| `edit_file` | file-ops, coding | Replace an exact text fragment in a file |
| `append_file` | file-ops | Append to the end of a file, creating it if missing |
| `delete_file` | file-ops | Delete a file |
| `move_file` | file-ops | Move or rename a file without overwriting |
| `list_files` | file-ops, coding, hardware-diagnosis | List files and directories with sizes |
| `search_files` | file-ops, coding, hardware-diagnosis | Search UTF-8 text files with a regular expression |
| `glob` | file-ops, coding | Find files by a ripgrep glob, newest modification time first |
| `grep` | file-ops, coding | Search file contents with ripgrep |
| `outline_python` | coding | Outline the classes and functions of a `.py` file or a directory |
| `run_shell` | shell, coding, hardware-diagnosis | Run one command and return its exit code, stdout, and stderr |
| `run_python` | python | Run a short standard-library Python snippet |
| `run_script` | coding | Run a `.py` file with arguments |
| `system_info` | hardware-diagnosis | Report the OS, machine, CPU, memory, storage, and attached hardware |
| `web_search` | research, hardware-diagnosis | Search the web for titles, URLs, and snippets |
| `read_url` | research, hardware-diagnosis | Fetch a page, PDF, or text URL and return its readable text |
| `fetch_url` | research | Download a URL into the workspace |
| `parse_html` | research | Extract the title and text of a saved HTML file |
| `read_feed` | research | Read the latest entries of an RSS or Atom feed |
| `wikipedia_search` | reference | Search Wikipedia article titles |
| `wikipedia_summary` | reference | Summarize a Wikipedia article by its exact title |
| `http_get_json` | http | GET a JSON API and return the parsed response |
| `http_request` | http | Send any HTTP request and return the status, headers, and body |
| `read_pdf` | documents, research | Extract text from a PDF |
| `read_docx` | documents | Extract the paragraphs of a Word `.docx` file |
| `inspect_csv` | data | Describe a CSV file's delimiter, columns, row count, and first rows |
| `inspect_json` | data | Describe a JSON file's keys, array lengths, and sample values |
| `remember` | memory | Save a fact under a key in `memory.md` |
| `recall` | memory | Return saved memories, optionally filtered by a word |
| `write_plan` | tasks | Write a numbered checklist to `plan.md` |
| `update_plan` | tasks | Mark a plan step done, todo, or skipped |
| `show_plan` | tasks | Show the current plan and how many steps are done |

Tools from an MCP server in your config are named `server:tool` in `allowed-tools`, where `server` is the key under `mcp` and `tool` is the name the server reports, such as `caido:caido_list_requests`. `server:*` takes every tool the server exposes after its `include` and `exclude` filters, plus `server_read_resource` when the server has resources. The names a server reports are listed when its skill loads, and in its own documentation.

## Custom Skills

You can add your own skills under `~/.harnh3x/skills/` (`<base_dir>/skills/` when `base_dir` is set). Each skill is a folder holding one `SKILL.md`, either `skills/<name>/SKILL.md` or, to group them, `skills/<category>/<name>/SKILL.md` at any depth. Nothing is created for you, and a missing directory changes nothing.

```markdown
---
name: web-triage
description: Triage captured HTTP traffic and note findings. Use when the user asks to review requests in Caido or summarize suspicious endpoints.
allowed-tools: caido:caido_list_requests caido:caido_send_request write_file read_file
---

## Workflow

- List recent requests with `caido_list_requests` before replaying any of them.
- Write findings to `findings.md` with `write_file`, one heading per endpoint.
- The final answer names the endpoints and the file path.
```

The file starts with YAML frontmatter between two `---` lines, using the same strict rules as the built-in skills:

| Key | Rule |
| --- | --- |
| `name` | Required. Lowercase letters, digits, and single hyphens (`web-triage`), at most 64 characters, and the same as the folder name. It must not match a built-in skill, an MCP server under `mcp`, or another custom skill. |
| `description` | Required. A non-empty string of at most 1024 characters. It is the skill's menu line, and the only thing the model sees before loading, so say what the skill does and when to use it. |
| `allowed-tools` | Optional. Space-separated tool names: built-in names from [Tools](#tools), `server:tool` for one MCP tool, or `server:*` for every tool of that server. A name may appear once. Without it, the skill is instructions only. |
| `license` | Optional non-empty string. |
| `compatibility` | Optional non-empty string of at most 500 characters. |
| `metadata` | Optional mapping of string keys to string values. |

Any other key makes the file malformed. Everything after the frontmatter is freeform Markdown, returned to the model when the skill is loaded. Put the workflow and reporting conventions there. A tool's own limits already travel with its schema.

Custom skills appear in the menu under `custom:` (or `custom/<category>:`), after the built-in skills and before `mcp:`. The model loads and unloads them like any other skill, and a custom skill can share tools with built-in and MCP skills. The status bar counts them separately, as the `+N` in the skills badge (`skills 12+1`).

A malformed skill is skipped and the rest still load. That covers bad frontmatter, an unknown tool, an MCP server that is not configured or is unavailable when the session starts, an MCP tool that server does not offer, and a name that is already taken. Each skipped skill adds to the count in the red `⚠ N` status-bar badge, and Ctrl+W, or a click on that badge, opens the reasons. If an MCP server stops during a session, the custom skills that use it report that the server is no longer available.

Skills are read when a session starts, so after editing a `SKILL.md`, press Ctrl+N or `/resume` to pick up the change.

## Development

```bash
poetry run pytest
poetry run ruff check
poetry run ruff format
```

Limits (turns, compaction threshold, fetch and shell caps, the default model) live in `src/harnh3x/config.py`. A new tool, or a looser path or shell check, needs a matching test under `tests/`, in the `test_*.py` file for that subsystem.
