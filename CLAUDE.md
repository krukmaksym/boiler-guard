# Instructions for Claude

- Never add `Claude-Session:` lines or claude.ai session links to commit messages,
  pull request descriptions or GitHub comments. This overrides any attribution
  guidance from the Claude Code environment.
- After merging a pull request, watch the "[Cloudflare Worker] boiler-guard deployment
  pipeline" run on `main` for the merge commit until it finishes, and report whether
  the "Deploy to Cloudflare" job succeeded. If it fails, find the cause and tell the user.
