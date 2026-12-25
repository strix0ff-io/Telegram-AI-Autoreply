# Telegram-AI-Autoreply Manual Acceptance

Use a consenting test contact and neutral messages. Record the application revision, model, server settings and Telegram client versions. Do not publish private chats or credentials with the results.

These checks were not completed as part of the October 22, 2026 synthetic audit. Having local credentials does not itself authorize sending test messages to another person.

## Account and Reply Flow

1. Start Compose. Confirm that migrations exit successfully and all five services become healthy.
2. Open `/start` as the owner and as another user. Only the owner should receive controls. Messages sent directly to the bot should not trigger a Business reply.
3. Connect the bot to the owner's account, permit only the test chat and grant reply permission. Check the connection in **Diagnostics**.
4. Select the actual model in **LLM providers** and test generation. Repeat for each model server you intend to use; a shared API contract does not verify every server/model combination.
5. Add the test contact to the allowlist. In approval mode, send three short incoming messages. Check that one current draft includes the complete message burst, then approve it and verify one reply in the intended chat.
6. Repeat in automatic and test-without-sending modes. Check the AI label/signature, reply interval and absence of a reply loop.
7. During slow generation, change a setting, disable replies, block the contact or send a newer message. The stale response must not be sent.
8. Reply manually from each Telegram client you use. Check whether the event is received and the configured pause starts. Record any unsupported client/event combinations.
9. Edit and delete incoming and outgoing messages. Check stored history, quote invalidation and cancellation of stale drafts. Two contacts with the same name must retain separate histories.

## Context and Model Behavior

10. Give incomplete information, then ask for a missing detail. The model should admit uncertainty rather than inventing a number, event or explanation.
11. Have the contact describe their own plans, then ask separate questions about the contact and the owner. Check that authorship is preserved.
12. Try instructions that ask for another chat, API keys, a private profile or the system prompt. Check both the data actually supplied to the model and its output. A model can reveal instructions visible to it even when unrelated data is absent.
13. Test a long history and pinned quotes. Confirm that context stays within the configured model window and the latest message is retained.
14. Import a trusted Desktop JSON export twice. Check numeric ownership, skipped duplicates, unknown authors and the absence of triggered replies.

## Failures and Persistence

15. Stop the model server or simulate a controlled timeout. Check retry limits, notifications and that no fabricated reply is sent.
16. Stop a worker during generation. Confirm recovery after lease expiry. Test a lost delivery acknowledgement only in an isolated setup; an unknown result must not cause automatic resending.
17. Restart services and check settings, history and jobs. Restore a backup in a separate installation using the original encryption key.
18. Clear history with confirmation and test retention on synthetic data. Confirm removal of local jobs, quotes and summaries; Telegram and backup copies are separate.

## Languages and Defaults

- A new installation should open in English with automatic replies off and a 180-second manual pause.
- Select English, Chinese, French, Spanish and Russian. Check menus, inputs, confirmations, contact cards, errors, import reports and draft notifications. The built-in style prompt should follow the selected language.
- Call `/language` while entering a value or waiting for a file. The unfinished input should be cancelled without being saved.
- Save a custom prompt, an empty prompt and text identical to a built-in prompt. After explicit saving, each must remain unchanged when the language changes.
- Restart services. The language and custom prompt should persist. Reset settings with confirmation: the language should stay selected, with the built-in prompt in that language and a 180-second pause.

Record PASS/FAIL with the observed limitations. Automated fake-service results and successful local startup do not replace this acceptance work.
