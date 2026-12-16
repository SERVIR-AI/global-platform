# AGENTS.md

Guidance for anyone changing this repo, people and coding agents alike.
[`README.md`](README.md) explains what the platform does and how to run it.

## Naming

- Name the domain thing, not its role in a sentence: `problem`, `receipt_id`, `contributor_id`, not `why`, `what`, `who` or `done`.
- Use one word per concept everywhere, the one in the list below.
- A function says what it does to which domain thing, such as `load_receipt` or `release_slot`, or names the value it returns, such as `gaps_citation`.
- A public name is unique across modules, so importing it by its bare name is never ambiguous.
  No module shares its package's name.
- Keep short names to a scope of a few lines, such as a comprehension or a loop index.
- Names that callers depend on stay as they are, even where they use another word: tool names and parameters, REST paths, CLI flags, config keys, stored fields and output text.

### Which word means what

Answers:

- **Evidence pack**: the numbered evidence `assemble_pack` gathers for one question and saves.
  In code, `pack` and `pack_id` mean this one only.
- **Domain pack**: one subject the platform answers about: food security, risk, land cover or a contributed one.
  Write it out, as in `domain_pack_id`.
  The tools' `pack` parameter and the stored `pack` field name a domain pack.
  The `app/packs/` package, its `packs_ext` folder, and the registry `PACKS` in `app/mcp/packs.py` (`app/mcp/pack_registry.py` once #101 moves it) keep `pack`, as the one named exception: contributed packs live in the package and import from it, and the registry keeps the package's word.
  Other names in the code that mean a domain pack, such as `choices_by_pack`, are renamed in the packs pass.
- **Report**: the saved result of checking one draft against its evidence pack.
- **Receipt**: the saved proof of one answer, which ties the question, the evidence pack and the report together.
- **Answer gate** and **contribution gate**: the checks on a draft and on a submission.
  Say which one; `gate/` is the answer gate.

Contributions:

- **Contribution**: one thing a person submits, and the platform's saved entry for it, from pending to approved, rejected or withdrawn.
- **Staged**: said of a contribution that waits for review and that only its contributor and reviewers can read.
  A request that shows what a submission would do and stores nothing is a **dry run**.
- **Caller**: the account making the current request.
  The account that sent a contribution is its **contributor**, even when the two are the same.
- **Problem**: one thing wrong with a submission, in words its contributor can act on.
- **Reason**: why anything else was declined, skipped or chosen.
  An **error** is an exception.

Data:

- **Feed**: one data source or contributed table that `feeds_query` can read.
  Its id is its `dataset`, as in the tool's parameter.
- **Record**: one line of data that a feed returns.
- **Row**: the platform's own entry for one thing it serves.
  Say which kind when two are in reach: `feed_row`, `layer_row`, `domain_pack_row`.
- **Corpus**: a domain pack's documents, which `corpus_search` reads.
- **Store**: the database, and nothing else.

Places and maps:

- **AOI**: the place a question is answered for, with everything fetched for it: its name, boundary file and clipped layers.
  An **area** is a size, in km² or hectares.
- **Boundary**: the polygon of an AOI, which layers are cut to and measured inside.
- **Severity**: the 1 to 5 grade of a hazard or risk map at a point, where 0 means none.
  A **class** is a type of land cover.
