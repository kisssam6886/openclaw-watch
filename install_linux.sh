#!/bin/bash
# OpenClaw Watch - Generic Linux Install Script

echo "🦞 Installing OpenClaw Watch (Linux)..."

# 1. Check for Docker
if ! command -v docker &> /dev/null; then
    echo "❌ Docker not found. Please install Docker first."
    exit 1
fi

# 2. Setup Directory
INSTALL_DIR="./openclaw-watch-deploy"
if [ ! -d "$INSTALL_DIR" ]; then
    mkdir -p "$INSTALL_DIR"
fi

echo "-> Installing to $INSTALL_DIR..."

# 3. Copy/Prepare Files
# (Simulated for this script - in real use, this might git clone)
if [ -d "deploy" ]; then
    cp -r deploy/* "$INSTALL_DIR/"
    cp -r server "$INSTALL_DIR/"
else
    echo "⚠️  Run this from the source root."
    exit 1
fi

# 4. Config
if [ ! -f "$INSTALL_DIR/.env" ]; then
    cp "$INSTALL_DIR/.env.example" "$INSTALL_DIR/.env"
    # Generate a random token for Linux users
    RAND_TOKEN=$(openssl rand -hex 16)
    sed -i "s/change-this-to-a-long-random-token/$RAND_TOKEN/" "$INSTALL_DIR/.env"
    echo "-> Generated random API token in .env"
fi

echo ""
echo "✅ Setup complete."
echo "1. cd $INSTALL_DIR"
echo "2. docker compose up -d --build"
echo "3. Visit http://localhost:8888"
echo ""
