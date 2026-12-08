#!/usr/bin/env bash
# Copyright (c) 2026 Charles KWON OhJun <charleskwonohjun@gmail.com>
# SPDX-License-Identifier: MIT
# Rebuild MakerBotZ18.orca_printer (a zip of the orca/ folder) after editing
# the JSON files, e.g. to put the real path of mbotmake into
# process/MakerBotZ18 SmartExtPlus.json -> "post_process".
set -e
cd "$(dirname "$0")/orca"
rm -f ../MakerBotZ18.orca_printer
zip -X -r ../MakerBotZ18.orca_printer bundle_structure.json printer filament process
echo "-> $(cd .. && pwd)/MakerBotZ18.orca_printer  (OrcaSlicer: File > Import > Import Configs)"
