const path = require("node:path");
const { getDefaultConfig } = require("expo/metro-config");

// Share the exact validated offline fixture/projection with the web reference.
// Do not copy it into the app or silently resolve a different model.
const config = getDefaultConfig(__dirname);
config.watchFolders = [path.resolve(__dirname, "../web")];
config.resolver.nodeModulesPaths = [path.resolve(__dirname, "node_modules")];
if (!config.resolver.sourceExts.includes("mjs")) config.resolver.sourceExts.push("mjs");
module.exports = config;
