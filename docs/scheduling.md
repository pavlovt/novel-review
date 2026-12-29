# Scheduling a daily run (Windows)

`scripts/schedule-task.ps1` registers a Task Scheduler job that runs `novel-review run`
every day, filling the `default_quota` from `config.yaml`.

```powershell
.\scripts\schedule-task.ps1                    # daily at 03:00, uses .venv\Scripts\novel-review.exe
.\scripts\schedule-task.ps1 -Time 02:30
.\scripts\schedule-task.ps1 -Exe C:\tools\novel-review.exe -WorkingDirectory D:\books
.\scripts\schedule-task.ps1 -Remove            # unregister
```

If Windows answers `running scripts is disabled on this system`, start it with
`powershell -ExecutionPolicy Bypass -File .\scripts\schedule-task.ps1`, followed by any of the options above.

Notes:

- The working directory must contain `config.yaml` and `novel_review.db` (the CLI defaults).
- `ANTHROPIC_API_KEY` must be set as a user environment variable for the account that runs the task. Without it
  the run downloads books with no AI review.
- The task starts when missed (`StartWhenAvailable`) and stops after 12 hours.
- A run started while another is going (in the app, say) goes beside it: the two never work on the same book, and take turns downloading from a site. Task Scheduler itself does not start the task again while it is still running.
- Check results on the dashboard (`novel-review serve`).
