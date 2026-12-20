import { greet } from "greet";

// The cache the install step was pointed at, blank for a package given none of the shared ones
const cache = process.env.BUN_INSTALL_CACHE_DIR ?? "";
await Bun.write("installed.txt", `${greet(Bun.version)}\n${cache}`);
