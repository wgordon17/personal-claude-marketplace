### Hard Gate

**No plan content goes into a file before the user has answered your questions.** That means a file in any folder, the temporary one included. It also holds when the task looks clear, when the user asks for light planning, and when another agent sent the prompt.

- **Full planning:** at least 3 rounds of questions, each sent after the answer to the one before.
- **Light planning:** 1 or 2 questions about the task.
- Then the Tracker Question, in both cases. Only the user can answer it: don't set the tracker to `none` yourself. List "None" first, because the first option is preselected and an issue would be public.

Ask with `request_user_input_async`, then end your turn. Go on when the answer is there. If you notice that you are about to create the plan file and have no answer yet, stop and ask.
