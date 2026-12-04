#!/usr/bin/env node

// The git hook's entry point for the dependency manifest check; see run_shipped_ascii_check.js for
// why the Python checks go through a node wrapper.
const path = require('node:path')

const { runPythonScript } = require('./python-runner')

const repoRoot = path.resolve(__dirname, '..')
const checkScript = path.join(repoRoot, 'scripts', 'check_dependency_manifests.py')

process.exit(runPythonScript(checkScript, process.argv.slice(2)))
