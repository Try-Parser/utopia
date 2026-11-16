const {test}=require('node:test'),assert=require('node:assert/strict'),{blocks}=require('./commands.js');
test('readable paragraphs, headings and both list styles preserve text and numbers',()=>{
  assert.deepEqual(blocks('# Next steps\r\n\r\nHello\nthere.\n\n- Ask\n- Read\n\n3. Start\n5) Finish'),[
    {type:'heading',text:'Next steps'},{type:'paragraph',text:'Hello\nthere.'},
    {type:'list',ordered:false,items:[{text:'Ask',number:null},{text:'Read',number:null}]},
    {type:'list',ordered:true,items:[{text:'Start',number:3},{text:'Finish',number:5}]}
  ]);
});
test('fenced code keeps HTML, fake headings and lists literal, including incomplete fences',()=>{
  assert.deepEqual(blocks('```html\n<img src=x onerror=alert(1)>\n# literal\n- literal\n```\nAfter'),[
    {type:'code',language:'html',text:'<img src=x onerror=alert(1)>\n# literal\n- literal'}, {type:'paragraph',text:'After'}
  ]);
  assert.deepEqual(blocks('~~~~js\n```\n~~~\nmore'),[{type:'code',language:'js',text:'```\n~~~\nmore'}]);
});
test('unknown markup, links and hostile HTML remain literal text',()=>{
  const input='<script>alert(1)</script>\n[click](javascript:alert(1))\n![image](https://example.com/x)';
  assert.deepEqual(blocks(input),[{type:'paragraph',text:input}]);
});
test('full bounded runner reply is retained without truncation',()=>{
  assert.equal(blocks('x'.repeat(16000))[0].text.length,16000);
});
