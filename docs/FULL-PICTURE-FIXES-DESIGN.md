# Fixes from the full picture review (29 Dec 2026)

Owner's word, 29 Dec 2026: "fix everything", on a review page that listed these faults and a recommended fix for each. Every change
here repairs something that already existed; nothing new is offered to the model, to MCP or to an agent.

## What changes

| Where | Before | Now |
|---|---|---|
| `codec_config.is_dangerous` | Git commands that throw work away passed the danger check | `_git_loses_work(cmd)` flags them: a hard reset, a forced clean, checkout or restore of files, stash drop and clear, a forced branch or worktree removal, a forced or deleting push. It reads the words after `git`, so a commit message that names such a command passes. `skills/terminal.py` is unchanged: it checks and runs the same lowercased text |
| `codec_vibe_chat`, `routes/vibe_chat`, `static/vibe-chat.js` | Vibe chat refused every message when chat is set to an online provider that is no registered cloud model | The refusal names the host, the page asks, and a yes sends that one message (docs/VIBE-CHAT-ROUTE-DESIGN.md, section 2) |
| `codec_read_aloud.py` (new), `codec_textassist.py` | Read Aloud stopped after 2,000 characters and could not be stopped | Reads the whole text in pieces; the same text again stops it; another text takes over |
| `skills/mouse_control.py` | "Where is the save button" clicked the button | It moves the pointer there and does not click |
| `skills/file_write.py`, `skills/file_ops.py`, `codec_write_policy.named_file` | "Append to file" replaced the file; a file name ended at its first space | "Append" and "add to" in the instruction add to the file; a quoted name, or a name with an extension, is read whole. The write policy that decides where files may go is unchanged and still runs on the result |
| `skills/memory_save.py`, `skills/memory_history.py` | A fact was cut at the letters "is" inside a word ("the establ" / "hed date") | Cut only at the word "is" (or "are", "equals", "=", ":") |
| `codec_runtime_context.this_machine` | Voice, wake word and sessions told the model it runs on "a Mac Studio M1 Ultra" on every buyer's computer | They name the computer it really runs on |
| `codec_auth.html` | "Unlock with PIN" was hard to read in the dark theme | Uses the text colour |
| `install.sh`, `README.md`, `DEMO_SCRIPT.md`, `codec_crews.py` | Linked to a web address that does not open | Link to the product page |

## Decisions

- **The git check is a confirmation trigger, not a boundary**, like the rest of `is_dangerous`. A shell alias or a script that calls git
  is not seen.
- **The provider's yes is a host name, not `true`.** The page can only confirm the address the server named, so a changed setting between
  the question and the yes is refused. No price is known, so there is no monthly cap; the dialog says that CODEC does not count it.
- **Read Aloud keeps one small file**, `~/.codec/read_aloud` (0600: process id and a hash, never the text). A second start finds it there.
  Nothing is stopped by force: the reader sees that the file is no longer its own and ends.
- **A name with spaces and without an extension still needs quotes**: "save to ~/Documents/plan content: ..." cannot be told apart from it.
- **On Windows** file names keep going through `codec_write_policy.path_in`, unchanged.

## Tests

`tests/test_dangerous_command.py` (commands that lose work, everyday git), `tests/test_vibe_chat.py`, `tests/test_vibe_chat_page.py`,
`tests/test_read_aloud.py`, `tests/test_ax_press.py`, `tests/test_file_write.py`, `tests/test_file_ops.py`, `tests/test_fact_split.py`,
`tests/test_buyer_identity.py`, `tests/test_win_words.py`.

## Roll back

Revert the commit and restart `codec-dashboard`, `codec-mcp-http`, `codec-agent-runner` and `open-codec`. No stored data changes shape.
