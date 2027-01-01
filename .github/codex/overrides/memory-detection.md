## Directory Detection

1. **Find the main checkout:** the first path that `git worktree list --porcelain` prints is `{main_worktree_path}`. Outside a Git repository, use the current folder.
2. **Find the memory folder:** take the first of `hack/`, `.local/`, `scratch/` and `.dev/` in `{main_worktree_path}`, else in the workspace, that holds at least 2 of `PROJECT.md`, `TODO.md`, `SESSIONS.md`, `NEXT.md` and `LESSONS.md`. Many projects use `hack/` for scripts, so the folder's name alone is not enough. This is `{memory_dir}`.
3. **Read** the folders in both places if both exist, `{main_worktree_path}` first. It holds the project's history; the workspace's folder only adds newer notes of this branch and never replaces it.
4. **Write** to the main checkout's folder if `test -w` says that you can. If not, or if the write is refused, don't ask for approval: write to `hack/` in the workspace, even if that folder is new, and tell the user the paths, because they are gone when the worktree is deleted. Put only your additions there, and no empty or placeholder notes.

If there is no memory folder at all, skip memory steps. Only `$session-start` and `$session-end` may create one for a project.

---
