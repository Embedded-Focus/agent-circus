# Recording the Demo and the Screenshots

The front page of the repository shows one terminal recording and two
screenshots. This page tells you how to make them again, for example
for a new release. You need a Linux host with KVM. You cannot record
them in a container.

| File | Content |
| --- | --- |
| `assets/demo.gif` | Terminal recording of Getting Started, about 45 seconds |
| `assets/dashboard-light.png` | Dashboard of the central proxy, light color scheme |
| `assets/dashboard-dark.png` | The same dashboard, dark color scheme |
| `assets/editor-acp.png` | An editor session with an agent over ACP |

## Prepare the Host

1. Install [VHS](https://github.com/charmbracelet/vhs). VHS records a
   terminal from a script file. It needs `ttyd` and `ffmpeg`.
2. Install `gifsicle` and `oxipng`. They make the files smaller.
3. Configure Pi on the host with a model provider, as Getting Started
   describes. agent-circus copies `~/.pi/agent/settings.json` and
   `~/.pi/agent/models.json` into the sandbox, so the demo uses this
   configuration and needs no API key. Use a fast model, because the
   demo waits for the agent. If the model runs on your host, make sure
   that the sandbox can reach it. In the sandbox, `localhost` is the
   sandbox itself, not your host.
4. Build the sandbox image before you record. The first build takes
   several minutes, and the demo must not show it:

   ``` shell
   uvx agent-circus build
   ```

5. Create the demo project:

   ``` shell
   export DEMO_DIR=/tmp/demo
   assets/demo/setup-demo-project.sh "$DEMO_DIR"
   ```

   Any directory works; the recording shows its path. Use a generic
   path such as `/tmp/demo` when you publish the recording, so no user
   name or home directory appears in it. The tape reads `DEMO_DIR` and
   falls back to `~/src/demo` when you do not set it.

   The project gets no configuration file, as in Getting Started. Only
   if your provider needs an API key, give the name of its variable as
   the second argument, and set the variable in the shell that runs VHS.

The recording shows the demo project path and, in the footer of Pi, the
account name. `DEMO_DIR` keeps the path generic. The account name still
appears in the shell prompt; record with an account named `user` if you
do not want yours in the recording.

## Record the Terminal Demo

Run VHS from the root of the repository:

``` shell
vhs assets/demo/demo.tape
gifsicle -O3 --lossy=60 -b assets/demo.gif
```

The script `demo.tape` runs these scenes:

1. `uvx agent-circus up` boots the sandbox of the project `demo`.
2. `uvx agent-circus exec` starts Pi. Pi gets the task to add tests for
   `slugify()` and to run them.
3. Pi stops, and `git status` on the host shows the new test file.
4. `uvx agent-circus ps` shows the running project.

The script hides the time in which the agent works. It continues when
the word `passed` from the pytest summary is on the screen. If Pi does
not show the pytest output, the script stops after 300 seconds with an
error. In that case, replace the line `Wait+Screen@300s /passed/` with
`Sleep 90s`.

Watch the GIF before you commit it. The agent answers differently in
each run. Record again if the answer is long or wrong. Keep the file
below 5 MB.

## Take the Screenshots

Use a browser window with a content size of 1280×800 pixels. Do not show
the browser toolbar or bookmarks. In Chrome, the DevTools command
"Capture screenshot" captures the page content at the exact size.

### Dashboard

1. Create two more projects next to `demo`, for example `api` and
   `website`, and boot them with `uvx agent-circus up`. The dashboard
   shows the workspace path of each project, so create them in generic
   directories such as `/tmp/api` and `/tmp/website` when you publish
   the screenshots.
2. Give one project the OpenCode web daemon, as
   [OpenCode Web Interface](../../docs/networking.md#opencode-web-interface)
   describes, so that the daemon column is not empty.
3. Start the proxy with `uvx agent-circus proxy`, and open the dashboard
   with `uvx agent-circus dashboard`.
4. Open the OpenCode web interface once, so that the traffic column
   shows activity.
5. Take the screenshot of the list view in the light color scheme. Save
   it as `assets/dashboard-light.png`.
6. Switch the color scheme to dark, and take the same screenshot again.
   Save it as `assets/dashboard-dark.png`. In Chrome DevTools, the
   rendering option "Emulate CSS media feature prefers-color-scheme"
   switches the scheme without a change to the desktop.

### Editor Session over ACP

1. Set up Emacs as
   [Setting up Editors to Work with ACP](../../docs/agents.md#setting-up-editors-to-work-with-acp)
   describes.
2. Open `slug.py` of the demo project on the left side and the agent
   session on the right side.
3. Give the agent a small task, and take the screenshot when the answer
   and the changed file are both visible.
4. Save it as `assets/editor-acp.png`. One color scheme is enough.

## Shrink and Commit

``` shell
oxipng -o 4 --strip safe assets/*.png
```

Remove the HTML comments around the images in `README.md`. Then open the
README on GitHub in light and dark mode and make sure that all images
load.
