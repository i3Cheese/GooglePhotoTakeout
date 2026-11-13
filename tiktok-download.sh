#!/bin/sh

folderName="tiktok-user_bulk-DL"

yt-dlp \
    --yes-playlist \
    -i \
    --download-archive "$folderName/arx.txt" \
    --playlist-reverse \
    \
    --progress \
    -P "$folderName/videos" \
    \
    -o "%(autonumber+0)04d_--_%(fulltitle)s_-_%(channel)s_--_[%(webpage_url_domain)s-%(id)s].%(ext)s" \
    --restrict-filenames \
    --trim-filenames 200 \
    \
    "https://www.tiktok.com/@foobar"
