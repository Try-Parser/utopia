UTOPIA TEAMS ASSISTANT

Run Utopia-Teams-Setup.exe. It installs for your Windows account and includes
Python/Tk, so a separate Python installation is not needed. Close an existing
Utopia Teams Assistant before upgrading.

On first launch, setup asks for your name, Microsoft Entra tenant/client IDs,
chibi style, project folders, and reply preferences. It detects installed Codex
or Claude automatically. Sign in with your work account; your organization may
require administrator approval of the Teams chat permissions.

The app is available from Start and the desktop shortcut. Existing settings,
sign-in and message history are preserved across upgrades and uninstall.
They stay in %LOCALAPPDATA%\Utopia\teams-assistant.

Use Windows Settings > Apps to uninstall. Application files are removed;
project folders and private settings are retained.

The ZIP, manifest, checksum and Install.ps1 beside the executable are verification
artifacts. Ordinary installation only requires Utopia-Teams-Setup.exe.

CLAUDE DESKTOP CONNECTOR (optional)

Utopia-Teams-Claude-Connector.mcpb lets Claude Desktop save short facts about
your own work for the assistant. Saved notes are not used in any reply until
you choose Use in the assistant's Learning window.

1. Install Utopia Teams Assistant and start replies once.
2. Double-click Utopia-Teams-Claude-Connector.mcpb (or Claude Desktop >
   Settings > Extensions > Advanced settings > Install Extension...), review
   it, then choose Install.
3. In a Claude chat, say: "Save what you know about my work to my Teams
   assistant." Claude tells you what was saved for review.
4. Optional automatic saving: add this to your Claude personal preferences
   (or a Project's instructions):
   "When I share lasting facts about my work, role, projects or how I want
   Teams replies written, save each as one short first-person sentence with
   my Teams assistant's save_work_context tool. Never save secrets, links,
   other people's private details or status that changes."
   Then set the tool to Always allow in Claude's connector settings (Tool
   permissions > save_work_context). It only queues notes for your review.
5. In the Learning window, notes from Claude Desktop show "From Claude
   Desktop". Choose Use to use one in replies, or Don't use to keep it out.
   To stop using an approved note, select it and choose Retire.

Quit Claude Desktop (or turn off the Utopia extension) before upgrading or
uninstalling the assistant: the extension runs the assistant's Python.
