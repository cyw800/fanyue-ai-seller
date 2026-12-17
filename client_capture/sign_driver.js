// 抖音 X-Bogus 签名驱动脚本
// 用法: node sign_driver.js <md5参数串>
// 输出: 一个 JSON 对象（包含 X-Bogus）
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const md5_param = process.argv[2];
if (!md5_param) {
    process.stderr.write('usage: node sign_driver.js <md5-param>\n');
    process.exit(1);
}

const code = fs.readFileSync(path.join(__dirname, 'sign.js'), 'utf8');

// sign.js 是浏览器环境脚本，需要放进沙箱：注入 require(解决 jsdom 依赖)，
// 并用 vm 执行，让顶层 function getSign 落到全局作用域。
const sandbox = {
    require,
    module: { exports: {} },
    exports: {},
    console,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    Buffer,
    process,
    global: undefined, // 占位，随后指向自身
};
sandbox.global = sandbox;

vm.createContext(sandbox);
try {
    vm.runInContext(code, sandbox, { filename: 'sign.js' });
    const ret = sandbox.getSign({ 'X-MS-STUB': md5_param });
    process.stdout.write(JSON.stringify(ret || {}));
} catch (err) {
    process.stderr.write('sign error: ' + (err && err.stack ? err.stack : String(err)) + '\n');
    process.exit(2);
}
