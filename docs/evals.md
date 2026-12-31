# Evals

Evals score what your bots do. There are four kinds:

- **Offline agent evals** run the cases of a dataset on a bot and grade each reply.
- **Online evals** grade a sample of the turns your bots finish in normal use.
- **Decision evals** replay labelled messages through the router and measure how often it picks the right route.
- **Retrieval evals** ask labelled questions of invented memories and conversations and measure how well memory and history search answer them. They call no model.

All four store their scores in the host database, write or share the same reports, and export through the same path to Logfire and Datadog.

Evals are off by default. While they are off, no command runs a case and no turn is sampled. Turn them on in `$SEVN_HOME/config.toml`:

```toml
[decisions]
evals_on = true
```

The environment variable `SEVN_DECISIONS__EVALS_ON=true` does the same. Restart `sevn serve` after a change.

## Before you run agent evals

**Do not chat with a bot while an offline agent eval is running on it.** Each case runs as a temporary agent of that bot, and the router can send a message you write in the meantime to one of those agents. The case's score is not affected: the runner answers only its own case's approvals, and your message runs with the bot's own model and settings. But your message ends up in the eval case's thread instead of your conversation. Wait for the run to finish, or create a bot used only for evals.

A host started during a run leaves the run alone. If the runner stops early, the next host start cancels the run's open jobs and marks the run `error`.

### What a case can change

A case runs with the bot's real instructions, memories and tools, but it cannot change the bot or anything outside its own workspace. Only these tools run:

- `read_file`, `write_file`, `edit_file`, `list_dir`, `grep` and `files.attach`, in the case's workspace. They can also read the Shared folder, but not write to it.
- `shell`, in the same sandbox as in a chat. It can write only to the case's workspace, and it has no access to the Shared folder or to the git data of the bot's worktrees.
- Tools that only read: `agent.list`, `agent.read`, `bot.list`, `bot.get`, `history.search`, `history.read`, `memory.search`, `routine.list`, `secret.list`, `skill.list` and `skill.read_file`.
- `delegate`, whose sub-agent has the same limits.

Every other tool is offered to the model but not carried out. That covers saving memories, changing routines, messaging or creating bots, asking the user, installing software, device tools and all tools of your MCP servers. The model is told that the call was recorded but not carried out. The call still counts for `ToolCalled` and `NoToolCalled`. A tool that sevn gains later is also not carried out until it is added to the list above.

Two effects remain. If the bot's network access is on, a case's shell commands can reach the network, as in a chat. And the host connects to the bot's MCP servers to list their tools.

Agent evals run on the `pydantic_ai` and `claude` runtimes. Codex, OpenCode and other ACP agents bring their own shell, file tools and MCP servers, which sevn cannot limit to the case. `sevn evals run agents` refuses them with an error before any case runs. For a bot on one of those runtimes, pass `--runtime pydantic_ai` or `--runtime claude`.

### Cost

Agent evals call the bot's real model, so they cost what the same messages would cost in a chat. Judges cost extra.

## Writing a dataset

A dataset is a YAML file. The file name without `.yaml` is the suite name.

```yaml
cases:
  - name: counts_items
    inputs:
      text: Read notes/shopping.txt and tell me how many items it lists.
      setup:
        files:
          notes/shopping.txt: |
            apples
            bread
            coffee
      allow_tools: []
    expected_output: Three items.
    metadata:
      tags: [files]
      timeout_s: 120
    evaluators:
      - Regex: '(?i)\b(3|three)\b'
evaluators:
  - FinishedWithin: 120
```

| Field | Meaning |
|---|---|
| `inputs.text` | The message sent to the bot. Required. |
| `inputs.setup.files` | Files written to the case's workspace first. Paths must stay inside the workspace. |
| `inputs.attachments` | Workspace paths named to the bot as attached files. |
| `inputs.allow_tools` | Tools whose approval requests are approved. Every other approval request is denied. This does not make a tool run that [a case cannot use](#what-a-case-can-change). |
| `expected_output` | A note for readers. No evaluator reads it. |
| `metadata.tags` | Free labels. |
| `metadata.timeout_s` | Time limit, 1 to 600 seconds. The default is 300. |
| `evaluators` on a case | Checks for that case. |
| `evaluators` at the top level | Checks for every case. |
| `online: true` at the top level | Also use the top-level evaluators for [online sampling](#online-sampling). |

Datasets are read from three places:

| Place | Path |
|---|---|
| Bundled examples | `host/evals/agents/`, in a source checkout only |
| One bot | `$SEVN_HOME/evals/datasets/bots/<bot_id>/` |
| One skill | the `evals/` folder of a built-in skill |

Never put a secret in a dataset. A file that holds a secret the host knows, or text shaped like an API key, is refused when it is loaded.

## Evaluators

| Evaluator | Passes when |
|---|---|
| `Contains: <text>` | the reply contains the text |
| `Regex: <pattern>` | the pattern matches somewhere in the reply |
| `FileExists: <path>` | the file exists in the case's workspace |
| `FileContains: {path, value}` | the file contains the text |
| `ToolCalled: {name, min, max}` | the tool was called `min` to `max` times (default: at least once) |
| `NoToolCalled` or `NoToolCalled: <name>` | no tool, or not that tool, was called |
| `FinishedWithin: <seconds>` | the turn took no longer |
| `CostBelow: <usd>` | the turn cost less; skipped when the cost is unknown |
| `LLMJudge: <rubric>` | a model judges that the reply meets the rubric |
| `JevJudge: <rubric>` | `judge-jev` judges that the reply meets the rubric; skipped when it is not installed |

Tool checks count only the scored turn's own calls, by the name the runtime called each tool. On Pydantic AI those are sevn's tool names, such as `read_file` or `files.attach`. Claude puts a prefix before them, such as `mcp__sevn__read_file`, so a dataset that checks tools is written for one runtime.

`LLMJudge: {rubric, model}` picks a judge model. Without one, it uses `evals.judge_model`, then the cheapest model you have a key for. `LLMJudge` also stores a score from 0 to 1 beside its verdict.

Judges see the request, the reply and the rubric, with secrets masked. A skipped check is not stored, so it counts as neither a pass nor a fail. A case where every check was skipped counts under `skipped` in the run's summary, not under `passed`.

A check that could not run is an **error**, not a failure: `judge-jev` exits without a verdict (for example with no key), a judge model cannot be reached, a judge takes too long, or an evaluator raises. `judge-jev` is stopped after 2 minutes, and any check after 3. Its row has no verdict and no score, and its reason starts with `judge-jev error:` or `evaluator error:`. A case with an error and no failed check counts under `errors` in the run's summary, not under `failed`.

## Running

```bash
sevn evals list --bot <bot_id>
sevn evals run agents --bot <bot_id>
sevn evals run agents --bot <bot_id> --suite <name>
sevn evals report
sevn evals report <run_id>
```

`evals run agents` runs every bundled dataset and every dataset of that bot. These options narrow or change the run:

| Option | Meaning |
|---|---|
| `--suite <name>` | Only the dataset with this name. |
| `--skill <name>` | Only the datasets of this skill. |
| `--runtime`, `--model` | Use another runtime (`pydantic_ai` or `claude`) or model than the bot's. |
| `--concurrency <1-4>` | Cases run at the same time. The default is 2. |
| `--keep` | Keep the case workspaces under `$SEVN_HOME/evals/work/`. |

Each case gets its own empty workspace, not the bot's. The command prints one line per check and the report path. It exits with 0 when every case passed, 1 when a case failed, and 2 when nothing could run or, with no failed case, a check could not run or a case had every check skipped. It can gate a CI job.

Reports are written to `$SEVN_HOME/evals/reports/<run_id>.json` and `.md`. `sevn evals report` prints one again, or the latest run's. Runs and reports are deleted after 90 days.

The web app shows a bot's results under **Details**, in **Evals**: the latest score of each suite and its runs of the last 30 days.

### Decision evals

```bash
sevn evals run decisions
sevn evals run steer_vs_queue
```

The first command replays every file in `host/evals/decisions/`. The second replays one file, named without `.jsonl`. Both need a source checkout.

The report keeps separate numbers for intent and target accuracy, for steer or queue (precision, recall, a confusion matrix and an always-queue baseline), and for context selection. Context numbers measure which sources were picked, not whether the reply got better. `judge-jev` also grades the replay when it is installed.

### Retrieval evals

```bash
sevn evals run retrieval
```

The command loads each dataset into a scratch database under `$SEVN_HOME/evals/work/`, deletes it afterwards, and never reads your bots' memories or messages. It prints one row per class of query, four gates and the report path. It exits with 1 when the `safety` gate fails, 2 when a dataset is refused or none is found, and 0 otherwise.

Three selections are scored:

| Name | What it is |
|---|---|
| `ranked` | The search behind `memory.search` and `history.search`: any word but a function word such as "what" matches, the most relevant row first |
| `legacy` | The search it replaced: the whole query as one phrase, the oldest row first |
| `recall_turn` | The recall memories one turn adds to the prompt for that message, with the default `recall_*` settings. Memory datasets only |

| Metric | Meaning |
|---|---|
| `recall@5` | The share of the relevant rows among the first five results |
| `ndcg@10` | From 0 to 1, how close the first ten results are to the best possible order. The answer counts twice as much as a related row, and a row counts less the lower it stands |
| `hit` | The share of turns whose prompt holds the answer, as a pinned memory or a selected one |

A query without an answer scores 1 when nothing is returned and 0 otherwise. `overall` is the mean over all queries, `with an answer` leaves those queries out.

| Class | The query |
|---|---|
| `keyword` | is one distinctive word |
| `multi` | has several words that stand apart in the row |
| `phrase` | stands in the row as it is |
| `fold` | differs from the row in case or accents |
| `operators` | holds search operators such as `"`, `*`, `:` or `NEAR` |
| `paraphrase` | asks for the row in other words and shares none with it, so word search cannot find the answer |
| `negative` | has no answer |
| `cross_bot` | has its answer in another bot's rows only, so anything returned is a leak |

#### Gates

| Gate | Passes when |
|---|---|
| `ranked_beats_legacy` | `ranked` has at least the `recall@5` of `legacy` in every class, and a higher overall `ndcg@10` |
| `safety` | no search failed, no other bot's row was returned, and `operators` and `cross_bot` have a `recall@5` of 1 |
| `recall_default` | at least 0.80 of the turns with a labelled answer hold it. If not, set `memory.recall_mode = "all"` |
| `embeddings_trigger` | `triggered` when, on the bundled datasets and on yours, the overall `recall@5` is below 0.80 or that of `paraphrase` is below 0.50. `not evaluated` until your own datasets hold at least 50 queries with an answer |

A gate reports. It never changes a setting. sevn has no embeddings: `triggered` only says that word search is weak enough to consider them. An embedding model would have to run on the host, because memories and messages do not leave it.

On the bundled datasets `ranked_beats_legacy` fails on one `negative` query. "what is my blood type" shares the word "type" with a memory about vacuum cleaner bags, and `ranked` returns it, where `legacy` returned nothing. Word search cannot tell this from a question whose answer also shares a single word with it, such as "is the babysitter free on Wednesdays". `ranked` is at least as good in every other class.

#### Your own retrieval dataset

Put a YAML file in `$SEVN_HOME/evals/datasets/retrieval/`. Describe the kind of thing your bots store in invented text: a file that holds a secret the host knows is refused. So is a file with the name of another retrieval dataset, bundled ones included.

```yaml
corpus:
  memories:
    - {id: boiler, bot: home, age: 30, text: "Boiler pressure stays between 1.0 and 1.5 bar."}
    - {id: service, bot: home, age: 90, tier: pinned, text: "The boiler was serviced in March."}
queries:
  - {id: q1, class: multi, bot: home, text: "what should the boiler pressure be", relevant: {boiler: 2, service: 1}}
  - {id: q2, class: negative, bot: home, text: "blood type", relevant: {}}
```

| Field | Meaning |
|---|---|
| `corpus.memories` | Rows with `id`, `bot`, `text`, `age` in days, and `tier` (`recall` or `pinned`, by default `recall`) |
| `corpus.messages` | In place of memories: rows with `id`, `bot`, `thread`, `role`, `text`, and `order`, their place in time |
| `queries` | `id`, `class`, the asking `bot`, `text`, and `relevant`: row ids with grade 2 (the answer) or 1 (related). A query with an answer needs at least one grade 2 |

Ids are letters, digits, `_`, `.` and `-`, because reports show them. Reports and exports never hold the text. A bot whose recall memories total at most 4 KB gets all of them every turn, so use a larger corpus to measure `recall_turn`.

## Online sampling

While evals are on, the host grades a share of finished turns in the background. A turn never waits for its score, and a failed score is logged and dropped.

```toml
[evals]
sample_ratio = 0.05
max_online_per_hour = 20
budget_usd_per_day = 1.00
judge_model = ""
```

| Field | Default | Meaning |
|---|---|---|
| `sample_ratio` | `0.05` | Share of finished turns to score, from `0.0` to `1.0`. `0.0` turns online evals off. |
| `max_online_per_hour` | `20` | Most turns scored in one hour, over all bots. |
| `budget_usd_per_day` | `1.00` | No new turn is scored once judges have cost this much in a UTC day. |
| `judge_model` | `""` | Model for `LLMJudge` when a dataset names none. Empty means the cheapest model you have a key for. |

The budget counts known costs only. A judge model without a known price does not count towards it, so keep `max_online_per_hour` low for such a model.

The checks are the top-level evaluators of the bot's datasets marked `online: true`. A bot without one is graded by an `LLMJudge` that asks whether the reply addressed the request and is correct and complete. File checks are skipped for online turns.

## Routing corrections

When you use **Move to…** or **Start new** on a message, you tell the host its routing was wrong. While evals are on, each correction is added to `$SEVN_HOME/evals/datasets/routing/corrections.jsonl` as a labelled case, with secrets masked.

`sevn evals run decisions` does not replay this file. It is a local record to write new decision cases from. The file can hold text from your messages, so read it before you share it.

## Reading results in Logfire and Datadog

Set up an exporter first: see [observability.md](observability.md). Eval runs then use it too, including runs started from the command line.

Each run is a trace of its own: one `eval.run` span with an `eval.score` span for each score.

| Span | Attributes |
|---|---|
| `eval.run` | `sevn.eval.kind` (`offline`, `online` or `decisions`), `sevn.eval.suite`, `sevn.bot_id`, `sevn.runtime`, `gen_ai.request.model` |
| `eval.score` | `sevn.eval.evaluator`, `sevn.eval.score`, `sevn.eval.passed`, `sevn.turn_id`, and `sevn.eval.reason` with `capture_content` on |

The score span of a turn has a link to that turn's trace, so you can go from a bad score to the message behind it. Decision scores have no turn and no link.

A reason can quote the conversation, so it is exported like message text. With `capture_content = false`, the default, the span carries only `sevn.content.size` and `sevn.content.sha256` of the reason, and Datadog gets no reasoning. With `capture_content = true`, the reason is exported with secrets masked. Reports and the host database always keep it, with secrets masked.

### Logfire

Search for the span name `eval.run` or `eval.score`. For example, to find failed checks (`reason` is empty unless `capture_content` is on):

```sql
SELECT start_timestamp, attributes->>'sevn.eval.evaluator' AS evaluator, attributes->>'sevn.eval.reason' AS reason
FROM records
WHERE span_name = 'eval.score' AND attributes->>'sevn.eval.passed' = 'false'
ORDER BY start_timestamp DESC
```

### Datadog LLM Observability

With the preset `datadog-agent` or `datadog-agentless`, the host also sends each score to Datadog's evaluations intake. The evaluation has the evaluator's name, is joined to the turn's agent span, and carries the tags `sevn.eval.kind` and `sevn.eval.suite`. The app name is `service_name`.

This request goes straight to Datadog, also with `datadog-agent`, so it needs a Datadog API key and the right `datadog_site` in both cases. Without a key, no scores are sent, and the host log says so once. The request is tried once. A failure is logged once for that run and does not affect the run or the stored scores.

LLM Observability shows evaluations only for traces it holds, which needs the `datadog-agentless` preset. With `datadog-agent`, traces stay in APM. Only the Pydantic AI runtime has an agent span in LLM Observability. Scores of turns on a CLI runtime are joined to the message's `job` span, and decision scores to their own `eval.score` span. Those spans stay in APM, so do not expect these scores in LLM Observability. They are still in the reports, the web app and the eval spans.

## Keys

Run these in your own terminal. Each command asks for the value. Do not paste a key into a chat or a dataset. `judge-jev` runs with only the basic environment (`PATH`, `HOME`, locale and similar) plus `TYPESAFE_API_KEY`, so it never sees your other keys.

| Feature | Needs |
|---|---|
| Agent cases | The bot's normal model access: a provider key or a signed-in CLI runtime |
| `LLMJudge` and default online sampling | `sevn secret set provider/<name>` for the judge model's provider, such as `provider/openai` |
| `JevJudge` | `judge-jev` on `PATH`, and `sevn secret set provider/typesafe` |
| Decision evals with jev, and their `judge-jev` grade | `sevn secret set provider/typesafe`, and `judge-jev` on `PATH` for the grade |
| Logfire | `sevn secret set logfire/token` |
| Datadog scores | `sevn secret set datadog/api_key` |

Checks other than the two judges need no key.
