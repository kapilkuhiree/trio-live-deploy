#!/bin/bash
# TRIO Live Setup Script
# Run: bash setup.sh

set -e

echo "====================================="
echo "TRIO Live Server Setup"
echo "====================================="

# Update system
echo "[1/5] Updating system..."
apt update && apt upgrade -y

# Install git
echo "[2/5] Installing git..."
apt install -y git

# Clone repository
echo "[3/5] Cloning TRIO repository..."
cd /opt
rm -rf trio
git clone https://github.com/kapilkuhiree/trio-live-deploy.git trio
cd /opt/trio

# Run provisioning
echo "[4/5] Installing Python and dependencies (5-10 minutes)..."
bash deploy/provision_ubuntu.sh

# Install service
echo "[5/5] Installing systemd service..."
bash deploy/install_systemd.sh

echo ""
echo "====================================="
echo "Setup Complete!"
echo "====================================="
echo ""
echo "Next steps:"
echo "1. Edit credentials: nano /opt/trio/.env"
echo "2. Test: cd /opt/trio && source .venv/bin/activate && python scripts/kite_token_refresh.py"
echo "3. Dry run: bash /opt/trio/deploy/start_live_daily.sh --dry-run --once"
echo ""
echo "IP for Zerodha whitelist: 202.66.172.93"
echo ""
