// typescript-eslint 8.x only speaks the TypeScript 6 API, while the project compiles with TS 7
// (native compiler, no JS API). Redirect `require("typescript")` to the side-by-side TS 6 package,
// for the lint process only. Remove when typescript-eslint supports TS >= 7.1.
const Module = require("node:module");
const original = Module._resolveFilename;
Module._resolveFilename = function (request, ...rest) {
  return original.call(this, request === "typescript" ? "@typescript/typescript6" : request, ...rest);
};
