---
name: research
description: Research a technical question in rounds - hypothesis, evidence, try to disprove it - and report with sources. Changes no files
argument-hint: "<question>"
disable-model-invocation: true
---

# Research: $ARGUMENTS

No question given: ask for one. Do not change any file.

Work in up to 3 rounds. Stop early when a round finds nothing that changes the answer.

1. **Hypothesis:** state what you expect and why.
2. **Evidence:** look in this order, several lookups at once:
   - this repository, its ADRs and git history;
   - the installed Home Assistant source in `.venv/lib/python3.14/site-packages/homeassistant/`, and Context7 for library docs if it is available;
   - the web: official docs, issue trackers, and people who disagree.
3. **Disprove it:** look for the case where it fails. Does it work on HA 2025.8 and current? With missing sensors? Is there a simpler way, such as an existing setting?
4. **Refine** the hypothesis for the next round.

Never put personal data, entity names from the user's home or code from private files in a search.

Report:
- **Answer** in two or three sentences, with how sure you are;
- **What was wrong** in the first hypothesis, if anything;
- **Options** with their trade-offs, and a recommendation;
- **Next steps**, not carried out;
- **Sources** you really read. Mark what you concluded yourself and what you could not check.
