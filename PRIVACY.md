# YDM Privacy Policy

_Last updated: 2026-12-13_

YDM is a download manager that runs entirely on your own computer. This
policy covers the YDM desktop app and the YDM browser extension.

## What YDM collects

**Nothing.** YDM has no accounts, no analytics, no ads, no trackers, and no
servers of ours. The developer never receives any of your data.

## How the extension works

- The extension communicates only with the YDM app running on your own
  computer at `127.0.0.1` (your machine). No data is sent to the internet
  by the extension.
- When you start a download that requires your login session, the extension
  passes that site's cookies to the YDM app on your own computer so the
  download can succeed. Cookies are used for that single download request,
  are never written to disk by YDM, and are never sent anywhere else. You
  can disable this in the extension settings.
- Your settings (server address, capture mode, filters, excluded domains)
  are stored locally in your browser.

## Clipboard monitor

The YDM desktop app can watch your clipboard for file links and suggest
downloads. Clipboard text is processed locally, is never stored, and is
never transmitted. Only downloadable URLs are extracted; links you dismiss
are remembered only as a cryptographic hash. The monitor can be turned off
at any time.

## Downloads

Files you download go directly from the source website to your computer.
YDM keeps a local list of your downloads (file names, URLs, progress) on
your machine so downloads can resume; this list never leaves your computer.

## Changes

If this policy changes, the updated version will be published in the YDM
GitHub repository.

## Contact

Questions: open an issue in the YDM GitHub repository:
https://github.com/mesbahimohammedyassirsolicode-star/Yum-download-manager
