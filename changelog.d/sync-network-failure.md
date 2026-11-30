- **Web chats after a dropped connection:** when claude.ai, ChatGPT, Hark or Muse doesn't answer the browser extension
  at all (the connection dropped, the Mac slept), it tries again a few seconds later instead of stopping with "Failed
  to fetch". If the site still can't be reached, the popup says so in plain words, without the red badge, and tries
  again a minute later. A tab closed or reloaded in the middle of a sync no longer counts as a failure, or holds up
  saving that site's chats for 15 minutes ([Saving chats as you use the sites](docs/sources.md#saving-chats-as-you-use-the-sites)).
  The extension needs version 1.3.1.
