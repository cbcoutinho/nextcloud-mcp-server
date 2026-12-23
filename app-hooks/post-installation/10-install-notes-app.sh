#!/bin/bash

set -euox pipefail

# shellcheck source=../lib/occ.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/occ.sh"

echo "Installing and configuring notes app for testing..."

# Check if development notes app is mounted at /opt/apps/notes
if [ -d /opt/apps/notes ]; then
    echo "Development notes app found at /opt/apps/notes"

    # Remove any existing notes app in apps (from app store or old symlink)
    if [ -e /var/www/html/custom_apps/notes ]; then
        echo "Removing existing notes in apps..."
        rm -rf /var/www/html/custom_apps/notes
    fi

    # Create symlink from apps to the mounted development version
    # Per Nextcloud docs: apps outside server root need symlinks in server root
    echo "Creating symlink: custom_apps/notes -> /opt/apps/notes"
    ln -sf /opt/apps/notes /var/www/html/custom_apps/notes

    echo "Enabling notes app from /opt/apps (development mode via symlink)"
    occ_retry app:enable notes
elif [ -d /var/www/html/custom_apps/notes ]; then
    echo "notes app directory found in apps (already installed)"
    occ_retry app:enable notes
else
    echo "notes app not found, installing from app store..."
    occ_retry app:install notes
    occ_retry app:enable notes
fi
