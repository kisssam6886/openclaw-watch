#!/bin/bash
# OpenClaw Watch - Unraid Quick Install Script

echo "🦞 Installing OpenClaw Watch on Unraid..."

# 1. Define Install Path
INSTALL_DIR="/mnt/user/appdata/openclaw-watch"
echo "-> Target directory: $INSTALL_DIR"

# 2. Create Directory
if [ ! -d "$INSTALL_DIR" ]; then
    mkdir -p "$INSTALL_DIR"
    echo "-> Created directory."
else
    echo "-> Directory exists."
fi

# 3. Copy Files (Assuming this script is run from the repo source)
# Ideally, users would git clone, but for now we assume file copy or upload.
# This script is a template for the user to run *after* uploading files.
# If running from within the uploaded folder:

if [ -f "deploy/docker-compose.yml" ]; then
    cp -r deploy/* "$INSTALL_DIR/"
    cp -r server "$INSTALL_DIR/"
    cp -r collector "$INSTALL_DIR/"
    echo "-> Copied files to $INSTALL_DIR"
else
    echo "⚠️  Could not find source files. Please run this script from the openclaw-watch root folder."
    exit 1
fi

# 4. Setup .env
if [ ! -f "$INSTALL_DIR/.env" ]; then
    cp "$INSTALL_DIR/.env.example" "$INSTALL_DIR/.env"
    echo "-> Created .env file."
    echo "❗ IMPORTANT: Please edit $INSTALL_DIR/.env and set your WATCH_API_TOKEN!"
else
    echo "-> .env already exists. Skipping."
fi

# 5. Instructions
echo ""
echo "✅ Installation files ready."
echo "Next steps:"
echo "1. Edit the config:  nano $INSTALL_DIR/.env"
echo "2. Go to dir:        cd $INSTALL_DIR"
echo "3. Start:            docker compose up -d --build"
echo ""
