;;; agent-shell-circus.el --- agent-shell integration for agent-circus -*- lexical-binding: t; -*-

;; Version: 0.4.1
;; Package-Requires: ((emacs "28.1"))
;; Keywords: agents, acp, agent-shell

;;; Commentary:

;; This file wires `agent-shell' to agent-circus. agent-circus runs agent
;; harnesses in a Microsandbox micro-VM and speaks ACP on its `exec'
;; subcommand:
;;
;;   agent-circus exec --acp -- <harness>
;;
;; `agent-shell-command-prefix' is only a PREFIX: agent-shell appends the
;; agent's own ACP command (for example `agent-shell-opencode-acp-command',
;; \='("opencode" "acp")) after it. The runner therefore returns the exec
;; prefix only; the per-agent defaults of agent-shell name the same
;; harnesses that ship in the sandbox image (opencode acp, pi-acp,
;; claude-agent-acp, codex-acp, vibe-acp).
;;
;; Maki is the exception: agent-shell does not know it, so this file adds
;; it to `agent-shell-agent-configs'. Enable the `maki' harness in the
;; agent-circus configuration, then run `agent-shell-circus-start-maki'
;; or select Maki in the agent list of `agent-shell'.
;;
;; agent-circus mounts the project at /workspace inside the sandbox. If you
;; change the mount in `[msb.mounts]', change
;; `rpo/agent-shell-circus-workspace-path' to match it.
;;
;; API keys stay out of this file. agent-circus reads `env_passthrough'
;; from its configuration and forwards those variables from the host.
;;
;; Logging: the ACP backend (acp.el) treats every non-empty stderr chunk
;; from the agent process as an API error and renders an error dialog for
;; it. agent-circus therefore silences stderr in ACP mode (`exec --acp')
;; and logs to the --log-file only; without --log-file it falls back to
;; /tmp/agent-circus-acp.log. Keep --log-file here so the logs land in a
;; predictable place.
;;
;; For agent-circus 1.x (Docker or Podman), use the configuration in the
;; README of the `v1' branch instead.
;;
;; Sandbox lifecycle: `agent-shell-circus-stop' stops the project
;; sandbox, `agent-shell-circus-remove' removes it (with a confirmation
;; prompt here, because the subprocess cannot ask), and
;; `agent-shell-circus-list' lists all configured projects. Each command
;; runs `agent-circus' on the host, asynchronously, and shows the result
;; in a read-only per-project buffer in `agent-shell-circus-output-mode'
;; (a `special-mode' derivative): press `q' to close the window and
;; bury the buffer. In an agent-shell buffer they act on the buffer's
;; working directory; in other buffers they act on
;; `default-directory'.
;;
;; Usage: put this file on your `load-path', then in your init file:
;;
;;   (require 'agent-shell-circus)
;;
;; To use Mistral Vibe's saved login, sign in with
;; `agent-circus exec -- vibe --setup' in a sandbox that mounts your host
;; ~/.vibe. With a version of agent-shell that supports `:none', add
;; this to your init file after the require above:
;;
;;   (setq agent-shell-mistral-authentication
;;         (agent-shell-mistral-make-authentication :none t))

;;; Code:

(require 'agent-shell)

(defgroup agent-shell-circus nil
  "agent-shell integration for agent-circus."
  :group 'agent-shell)

(defcustom rpo/agent-shell-circus-workspace-path "/workspace/"
  "Workspace path inside the agent-circus sandbox, with a trailing slash."
  :type 'string
  :group 'agent-shell-circus)

(defun rpo/agent-shell-circus-resolve-path (path)
  "Resolve PATH between local filesystem and the sandbox workspace.

For example:

- /workspace/README.md
    => /home/you/projects/my-project/README.md
- /home/you/projects/my-project/README.md
    => /workspace/README.md"
  (let* ((cwd (file-name-as-directory (expand-file-name (agent-shell-cwd))))
         (guest-path rpo/agent-shell-circus-workspace-path)
         ;; The agent chooses PATH. Collapse ".." before the prefix tests,
         ;; or a path such as CWD/../../.bashrc leaves the project.
         (path (expand-file-name path)))
    (cond
     ;; Local -> sandbox
     ((string= (file-name-as-directory path) cwd)
      guest-path)
     ((string-prefix-p cwd path)
      (concat guest-path (string-remove-prefix cwd path)))
     ;; Sandbox -> local
     ((not agent-shell-text-file-capabilities)
      (error "Refuse to resolve to local filesystem with text file capabilities disabled: %s" path))
     ((string-prefix-p guest-path path)
      (let ((local-path (concat cwd (string-remove-prefix guest-path path))))
        ;; This test follows symlinks, so a link cannot leave the project.
        (if (file-in-directory-p local-path cwd)
            local-path
          (error "Resolves to path outside of working directory: %s" path))))
     (t
      (error "Unexpected path outside of workspace folder: %s" path)))))

(defun agent-shell-circus--workspace ()
  "Return the workspace directory this buffer acts on.

In an agent-shell buffer this is the buffer's working directory;
elsewhere it is `default-directory'.

The result is absolute: `agent-shell-cwd' may return a path with a
literal `~', which agent-circus does not expand."
  (expand-file-name
   (if (derived-mode-p 'agent-shell-mode)
       (agent-shell-cwd)
     default-directory)))

(define-derived-mode agent-shell-circus-output-mode special-mode "agent-circus"
  "Major mode for agent-circus command output buffers.

Read-only log of an asynchronous `agent-circus' run. Press `q'
to close the window and bury the buffer; the next `agent-circus'
run reuses and erases it.")

(defun agent-shell-circus--process-filter (process string)
  "Insert output STRING of PROCESS into its read-only output buffer.

The default process filter cannot insert into a read-only
buffer, so the output buffers use this filter instead."
  (when (buffer-live-p (process-buffer process))
    (with-current-buffer (process-buffer process)
      (let ((inhibit-read-only t)
            (at-process-mark (= (point) (process-mark process))))
        (save-excursion
          (goto-char (process-mark process))
          (insert string)
          (set-marker (process-mark process) (point)))
        (when at-process-mark
          (goto-char (process-mark process)))))))

(defun agent-shell-circus--sentinel (process _event)
  "Report the exit status of PROCESS in the echo area."
  (when (memq (process-status process) '(exit signal))
    (if (zerop (process-exit-status process))
        (message "%s: done" (process-name process))
      (message "%s: failed (exit %s); see buffer *%s*"
               (process-name process)
               (process-exit-status process)
               (process-name process)))))

(defun agent-shell-circus--run-async (args workspace)
  "Run `agent-circus' with ARGS for WORKSPACE asynchronously.

Output goes to a read-only per-project buffer named *agent-circus
PROJECT* in `agent-shell-circus-output-mode'.

:returns: the process object.
"
  (let* ((workspace (expand-file-name workspace))
         (project (file-name-nondirectory
                   (directory-file-name workspace)))
         (name (format "agent-circus %s" project))
         (buffer (get-buffer-create (format "*%s*" name))))
    (with-current-buffer buffer
      (let ((inhibit-read-only t))
        (erase-buffer))
      (agent-shell-circus-output-mode)
      (setq default-directory workspace))
    (let ((default-directory workspace))
      (make-process
       :name name
       :buffer buffer
       :command (append (list "agent-circus") args)
       :connection-type 'pipe
       :filter #'agent-shell-circus--process-filter
       :sentinel #'agent-shell-circus--sentinel))
    (pop-to-buffer buffer)))

(defun agent-shell-circus-stop ()
  "Stop the project sandbox of the current buffer's workspace.

Runs `agent-circus stop' on the host. Any running agent-shell
session keeps its buffer, but the guest harness goes away with the
sandbox."
  (interactive)
  (agent-shell-circus--run-async
   (list "stop" "--workspace" (agent-shell-circus--workspace))
   (agent-shell-circus--workspace)))

(defun agent-shell-circus-remove (&optional volumes)
  "Remove the project sandbox of the current buffer's workspace.

Runs `agent-circus rm -f' on the host after a confirmation prompt.
The persistent docker volume is kept; with VOLUMES (prefix arg
\\[universal-argument]) pass `--volumes' and delete it with all
its docker images and data. Host-mounted files such as the
workspace bind mount are never affected."
  (interactive "P")
  (let* ((workspace (agent-shell-circus--workspace))
         (args (append (list "rm" "-f")
                       (when volumes (list "--volumes"))
                       (list "--workspace" workspace))))
    (when (yes-or-no-p
           (format "Remove sandbox for %s%s? "
                   (abbreviate-file-name (expand-file-name workspace))
                   (if volumes " including its docker volume" "")))
      (agent-shell-circus--run-async args workspace))))

(defun agent-shell-circus-list ()
  "List configured agent-circus projects and their status.

Runs `agent-circus ps' on the host, which shows all configured
projects, not only the current one."
  (interactive)
  (agent-shell-circus--run-async (list "ps")
                                 (agent-shell-circus--workspace)))

(defun rpo/agent-shell-circus-runner (_buffer)
  "Return the agent-circus exec command prefix for any agent.

The prefix is the same for every agent-shell buffer, so the buffer
argument is unused.

This returns the prefix only. agent-shell appends the agent's own
ACP command (for example \\='(\"opencode\" \"acp\") for OpenCode)
after the prefix. Do NOT add a harness command to the prefix: the
doubled command makes the guest harness reject its arguments."
  (list "agent-circus" "--log-level" "DEBUG"
        "--log-file" "/tmp/agent-circus.log"
        "exec" "--acp" "--"))

(defun agent-shell-circus-make-maki-config ()
  "Return the agent-shell configuration for Maki.

agent-shell has no built-in support for Maki. The `maki' harness must
be enabled in the agent-circus configuration."
  (agent-shell-make-agent-config
   :identifier 'maki
   :mode-line-name "Maki"
   :buffer-name "Maki"
   :shell-prompt "Maki> "
   :shell-prompt-regexp "Maki> "
   :welcome-function #'agent-shell-welcome-message
   :client-maker (lambda (buffer)
                   (agent-shell--make-acp-client
                    :command "maki"
                    :command-params '("acp")
                    :context-buffer buffer))
   :install-instructions "Enable `maki' in the agent-circus configuration."))

(defun agent-shell-circus-start-maki ()
  "Start a new Maki session in the project sandbox."
  (interactive)
  (agent-shell--dwim :config (agent-shell-circus-make-maki-config)
                     :new-shell t))

(with-eval-after-load 'agent-shell
  (setq acp-logging-enabled t)
  (setq agent-shell-command-prefix #'rpo/agent-shell-circus-runner)
  (setq agent-shell-path-resolver-function #'rpo/agent-shell-circus-resolve-path)
  (setq agent-shell-file-completion-enabled t)
  ;; A function value computes the agent list itself and cannot take an
  ;; entry; it must add `agent-shell-circus-make-maki-config' on its own.
  (unless (functionp agent-shell-agent-configs)
    (add-to-list 'agent-shell-agent-configs
                 #'agent-shell-circus-make-maki-config t))

  ;; Bindings avoid upstream agent-shell-mode-map keys (C-c C-c/C-m/C-v/
  ;; C-t/C-o/C-s) and the compose-buffer keys (C-c C-p/C-k/C-h), as well
  ;; as C-c C-g for session-mode cycling configured in the init file.
  ;; The lowercase C-c C-<letter> block is exhausted by the inherited
  ;; comint-mode-map (C-c C-r, C-c C-l, C-c C-d, ...), so use C-c
  ;; <letter> instead. That block is by convention reserved for user
  ;; bindings, which is what this personal configuration is.
  (define-key agent-shell-mode-map (kbd "C-c q") #'agent-shell-circus-stop)
  (define-key agent-shell-mode-map (kbd "C-c r") #'agent-shell-circus-remove)
  (define-key agent-shell-mode-map (kbd "C-c o") #'agent-shell-circus-list))

(provide 'agent-shell-circus)
;;; agent-shell-circus.el ends here
