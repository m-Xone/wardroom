const isOdd = require('is-odd');
if (!isOdd(3) || isOdd(4)) process.exit(1);
console.log('node project ok', process.version);
