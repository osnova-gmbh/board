import globals from "globals";

// Static checks: focus on control-flow and expression bugs.
export default [{
  files: ["static/board.js"],
  languageOptions: {ecmaVersion: 2022, sourceType: "script", globals: globals.browser},
  rules: {
    "no-undef": "error", "constructor-super": "error", "for-direction": "error",
    "getter-return": "error", "no-async-promise-executor": "error",
    "no-class-assign": "error", "no-compare-neg-zero": "error",
    "no-cond-assign": "error", "no-const-assign": "error",
    "no-constant-binary-expression": "error", "no-debugger": "error",
    "no-dupe-args": "error", "no-dupe-class-members": "error",
    "no-dupe-else-if": "error", "no-dupe-keys": "error",
    "no-duplicate-case": "error", "no-ex-assign": "error",
    "no-fallthrough": "error", "no-invalid-regexp": "error",
    "no-loss-of-precision": "error", "no-promise-executor-return": "error",
    "no-self-assign": "error", "no-setter-return": "error",
    "no-sparse-arrays": "error", "no-this-before-super": "error",
    "no-unexpected-multiline": "error", "no-unreachable": "error",
    "no-unsafe-finally": "error", "no-unsafe-negation": "error",
    "no-unsafe-optional-chaining": "error", "use-isnan": "error",
    "valid-typeof": "error"
  }
}];
