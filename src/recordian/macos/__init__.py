"""macOS-native dictation backends (AVFoundation capture, pasteboard commit, osascript notify).

Each module plugs into the existing backend seams in ``linux_dictate`` / ``linux_commit`` /
``linux_notify`` / ``lexicon.context``; nothing here runs unless ``sys.platform == "darwin"``.
"""
