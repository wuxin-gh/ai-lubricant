package main

// 出票 / 导入脚本随二进制内嵌，运行时写到 <state>/runner.js 再交给 node 执行。

import _ "embed"

//go:embed assets/mint.js
var mintScript string

//go:embed assets/import.js
var importScript string