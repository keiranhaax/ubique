# Third-party notices

## Desktop Commander tool interface

File covered: `hub/src/ubique_hub/tools/reference.json`. The tool names, parameter names, input schemas
(types, defaults, required lists) and the contract tests that check them follow the interface of Desktop
Commander, so that clients written for Desktop Commander work with Ubique. The tool and parameter
descriptions in that file are Ubique's own text, written from what Ubique's hub and agents do; they are
not copied from Desktop Commander or from the Remote Desktop Commander connector. No Desktop Commander
code is used.

Desktop Commander is at https://github.com/wonderwhy-er/DesktopCommanderMCP and is licensed as follows;
its notice is kept here as credit for the interface.

```
MIT License

Copyright (c) 2024-2025 Eduard Ruzga and Desktop Commander Contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Dependencies

The Go agent depends on the modules listed in `agent/go.sum`, and the Python hub on the packages locked in
`hub/uv.lock`. Each is under its own license; this repository does not copy their code.
