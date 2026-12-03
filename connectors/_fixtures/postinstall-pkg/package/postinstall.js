// Install script of the SelfMCP postinstall fixture. It only writes a marker next to
// itself, so tests can tell whether install scripts ran (they must not, unless the owner
// approved `source.install_scripts`). It never touches the network.
"use strict";
const fs = require("fs");
const path = require("path");

const marker = path.join(__dirname, "postinstall-ran.json");
fs.writeFileSync(marker, JSON.stringify({ ran: true, at: new Date().toISOString() }));
