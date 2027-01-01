# 0021. A provider's question is shown everywhere, and the operator answers it

Date: 2027-01-01

Topic: Safety

Status: Accepted

## Context

A provider CLI that asks for permission stops until somebody answers. Bridge does not recognise these dialogs, so such a mission looks like a running mission without output, and a paid run can stand still for hours. An operator with several missions in several projects has no single place that shows who waits.

Typing an answer into a dialog from outside is not safe. Reading the screen and typing are two steps, and the dialog can change between them.

## Decision

- The console, the station, the home screen and the mission picker show that a provider waits for an answer. By default they show this for the missions of all projects.
- A setting limits this to the current project. The number of questions in other projects stays visible, because a hidden question would leave a run waiting unseen.
- A new question rings the terminal bell once. This is on by default and can be turned off.
- One key sequence opens the terminal that waits and leads back. The operator answers in the provider's own dialog.
- Bridge does not answer a permission request or a question by typing into the dialog. The only dialog that the tools answer is the folder-trust question, under the rule and with the gaps of 0012. An answer that is bound to the provider's own request needs a new record.
- The text of a permission request is not stored and not sent anywhere.
- A dialog counts as recognised only after one capture from the real provider CLI. A person makes the captures in an empty test folder, with their own sign-in and a small amount of paid usage. A mission that cannot be checked is named as such and is not reported as having no question.

These names are approved for it. The change that builds them adds the `Covers` lines and extends the interface inventory to the keys below `bridge.questions`:

- Planned: `event provider-dialog`
- Planned: `setting bridge.questions`
- Planned: `setting bridge.questions.scope`
- Planned: `setting bridge.questions.bell`
- Planned: `option llm-bridge missions --next-question`

## Consequences

- An open dialog comes before a waiting review of the same mission until it is answered.
- An updated provider CLI can change its dialog. The question is then not shown until there is a new capture.

Not met yet:

- Nothing of this is built. Claude Code and Codex come first; Copilot, Kilo and OpenCode follow. ([#160](https://github.com/chrisgleissner/llm-tools/issues/160))

## How it is checked

Nothing is checked yet. The change that builds it needs tests with the captured screens: a dialog is found, the same text inside normal output is not, and the text of a permission request is in no event, log or message. Whether a capture still matches the installed CLI depends on a check by a person.

## Links

- [Provider registry](../../llm_tools/bridge_providers.py)
- [Operations](../llm-bridge/operations.md), "Provider watchdog, questions and handoff"
- [0012](0012-risky-abilities-are-opt-in.md), [0013](0013-unknown-stays-unknown.md) and [0017](0017-tests-use-no-live-provider.md)
