# Delegate to other AI models

> Passes a task to another AI model or agent that you registered, and brings its answer back into the chat.

## What it does

You register other models under Settings, “AI models the assistant can command”. There are three kinds:

- **API models**: any OpenAI-compatible address (Ollama, LM Studio, OpenAI and others) or Anthropic;
- **command-line agents** on a paired device: Claude Code, Codex CLI, Gemini CLI or Ollama;
- **desktop chat apps**, used through their window.

The skill finds the model you name (by its name or a nickname), sends it the task without the “ask … to” part, and shows
its answer with a log of the steps. It can also list your registered models and what each one is good at. Nothing is
registered by default.

## When the AI uses it

When you name another AI model, or ask which ones it can use.

- “Ask Codex to add type hints to utils.py”
- “Have the local llama summarise these meeting notes”
- “Compare your answer with Gemini”
- “Which AI models can you command?”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `model` | text, up to 60 characters | no | Name or nickname of the model; found in your request when missing |
| `prompt` | text, up to 8,000 characters | no | The task, written so it stands on its own: the other model cannot read this chat |
| `folder` | text, up to 400 characters | no | Command-line agents only: the folder to work in, inside the agent's allowed folder |

**You get:** the other model's answer, shortened if it is very long, with a log of what was done; or the list of models
you registered.

## What needs approval

The tool asks before it sends your prompt to a cloud API, a command-line agent on a device or a desktop app, and the
dialog shows the exact prompt. A local API model (on this PC or your home network) answers without asking, because the
prompt stays on your network. No password is needed.

## Limits and safety

- Only models you registered can be asked. A cloud provider sees the prompts you approve, so check them.
- Command-line agents run without a shell, inside their allowed folder.
- API keys are stored encrypted and are never shown again.
- The prompt, the answer and the time are limited (`LIMIT_AI_MODEL_PROMPT_CHARS`, `LIMIT_AI_MODEL_REPLY_CHARS`,
  `LIMIT_AI_MODEL_TIMEOUT_S`).
- Run limits: at most 2 steps, 900 seconds per run and 60 runs per hour.

## Version

Version **1.1.0** · built-in skill, file `model-delegation.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `delegate`: giving a task to another AI model the user registered (“ask the local llama to write a haiku”). Tools: `models.ask`, `models.list`

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `model-delegation.md`. The version
inside the app also has program code, so some of the behaviour described above is simpler here. Steps that can need
your approval ask every time.
