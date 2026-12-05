# Record the Getting Started demo of the README as assets/demo.gif.
#
# Run from the repository root on a host with KVM:
#
#   DEMO_DIR=/tmp/demo vhs assets/demo/demo.tape
#
# DEMO_DIR is the host directory of the demo project. It defaults to
# ~/src/demo. Use a generic path such as /tmp/demo when you publish the
# recording, so no user name appears in it.
#
# Read assets/demo/README.md first. It lists what the host must prepare.

Output assets/demo.gif

Require uvx
Require git

Set Shell "bash"
Set FontSize 16
Set Width 1200
Set Height 720
Set Padding 24
Set Theme "Catppuccin Mocha"
Set WindowBar Colorful
Set TypingSpeed 45ms
Set CursorBlink false

# Hidden setup: a short prompt, and no sandbox from an earlier run.
# UV_PRERELEASE lets uvx pick 2.0.0rc versions. Remove it after 2.0.0.
Hide
# VHS cannot escape double quotes in a string, so use single quotes for
# PS1 and leave the cd word unquoted. This assumes DEMO_DIR has no spaces.
Type "export PS1='$ ' UV_PRERELEASE=allow; cd ${DEMO_DIR:-$HOME/src/demo} && uvx agent-circus rm -f demo >/dev/null 2>&1; clear"
Enter
Sleep 10s
Show

# Scene 1: boot the sandbox.
Type "uvx agent-circus up"
Sleep 500ms
Enter
Wait+Screen@120s /is running/
Sleep 2s

# Scene 2: start Pi in the sandbox and give it a task.
Type "uvx agent-circus exec"
Sleep 500ms
Enter
Sleep 5s
Type "Add pytest tests for slugify() in tests/test_slug.py. Run them with: uv run --with pytest pytest"
Sleep 1s
Enter
Sleep 6s

# The agent needs an unknown time. Hide the wait, and continue when the
# pytest summary ("3 passed in 0.02s") is on the screen.
Hide
Wait+Screen@300s /passed/
Sleep 2s
Show
Sleep 5s

# Scene 3: leave Pi. The new file is on the host.
Ctrl+D
Wait@15s /\$\s*$/
Sleep 1s
Type "head -n 12 tests/test_slug.py"
Sleep 500ms
Enter
Sleep 4s

# Scene 4: the project runs until you stop it.
Type "uvx agent-circus ps"
Sleep 500ms
Enter
Sleep 4s
