// 使用页面实际函数检查嵌套详情及翻页查询。
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const html=readFileSync(new URL('../webui/editor.html',import.meta.url),'utf8').replace(/\r\n/g,'\n');
const metadata=JSON.parse(html.match(/const PAGE_METADATA=(.*);\n/)[1]);
function source(name){const start=html.indexOf(['showDetail','renderDiaryPublication'].includes(name)?'async function '+name:'function '+name);return html.slice(start,html.indexOf('\n}\n',start)+3)}
class Element{
 constructor(tag){this.tag=tag;this.children=[];this.style={};this.textContent=''}
 insertBefore(item,before){this.children.splice(this.children.indexOf(before),0,item)}
 removeAttribute(name){delete this[name]}
 append(...items){this.children.push(...items)}
 replaceChildren(){this.children=[]}
 showModal(){this.open=true}
 remove(){this.removed=true}
}
function nodes(element){return [element,...element.children.flatMap(nodes)]}
for(const [page,category,selection,field] of [['diary','diary','entry','material'],['records','experience','record','history']]){
 const row={id:'record-id',detail_kind:category,content:'日记正文',details_text:'地点：公园',summary:'阅读',source_label:'交互观测'};
 const document={body:new Element('body'),createElement:tag=>new Element(tag)};const calls=[];
 const maibot={query:async(name,args)=>{if(name==='diary_publication')return {record:{},connection:{status:'尚未检查'},mode:'关闭',visibility:'好友'};calls.push({name,args});return {text:'详情第'+args.page+'页',page:args.page,pages:2}}};
 const valueOf=reference=>reference?.source===selection?row[reference.field]:reference;
 const show=new Function('document','maibot','valueOf','run',source('renderPager')+source('renderDiaryPublication')+source('showDetail')+';return showDetail')(document,maibot,valueOf,work=>work());
 const declaration=metadata[page].view.content.find(item=>item.type==='dialog');
 await show(declaration,row);
 assert.equal(calls[0].name,'record_detail');assert.deepEqual(calls[0].args,{category,record_id:'record-id',field,page:1});
 assert(nodes(document.body).some(node=>node.textContent.includes('详情第1页')));
 if(page==='diary')assert(nodes(document.body).some(node=>node.tag==='details'));
 if(page==='records')assert(nodes(document.body).some(node=>node.textContent.includes('地点：公园')));
 const next=nodes(document.body).find(node=>node.textContent==='下一页');await next.onclick();
 assert.equal(calls[1].args.page,2);assert(nodes(document.body).some(node=>node.textContent.includes('详情第2页')));
 assert.equal(nodes(document.body).find(node=>node.textContent==='下一页').disabled,true);
}
console.log('日记折叠素材与经历历史翻页通过');

// 空间发布在页面内确认，适用于 MaiBot 的内嵌页面。
{
 const document={body:new Element('body'),createElement:tag=>new Element(tag)};
 const confirm=new Function('document',source('confirmPublication')+';return confirmPublication')(document);
 const accepted=confirm('仅自己可见');let box=document.body.children.at(-1);
 nodes(box).find(n=>n.textContent==='确认').onclick();assert.equal(await accepted,true);assert(box.removed);
 const cancelled=confirm('核对结果');box=document.body.children.at(-1);
 nodes(box).find(n=>n.textContent==='取消').onclick();assert.equal(await cancelled,false);
 assert(!source('renderDiaryPublication').includes('window.confirm'));
}
console.log('空间发布页面内确认通过');

// 已发布记录展示当时的可见范围，配置修改后仍保留发布时的值。
{
 const document={createElement:tag=>new Element(tag)},dialog=new Element('dialog');
 const maibot={query:async()=>({mode:'关闭',visibility:'好友',connection:{status:'尚未检查'},record:{status:'已发布',content:'测试',visibility:'仅自己',published_at:'2026-11-09T15:57:35+08:00'}})};
 const render=new Function('document','maibot',source('renderDiaryPublication')+';return renderDiaryPublication')(document,maibot);
 await render(dialog,{id:'2026-11-03',status:'已生成'});
 assert(nodes(dialog).some(n=>n.textContent.includes('仅自己可见 · 已发布')));
 assert.equal(nodes(dialog).find(n=>n.textContent==='发布到空间').disabled,true);
}
console.log('已发布可见范围与重复发布按钮状态通过');

// 连接检查和取消发布保留编辑内容，发布按钮可直接使用当前输入。
{
 const document={createElement:tag=>new Element(tag)},dialog=new Element('dialog'),calls=[];
 const maibot={query:async()=>({mode:'手动发布',visibility:'好友',connection:{status:'已连接'},record:{status:'草稿',content:'原草稿'}}),action:async(name,args)=>{calls.push(args);return {message:'已完成'}}};
 const render=new Function('document','maibot','run','tracked','waitOperation','confirmPublication',source('renderDiaryPublication')+';return renderDiaryPublication')(document,maibot,work=>work(),async(button,title,work)=>work(()=>{}),async result=>result.message,async()=>false);
 await render(dialog,{id:'2026-11-09',status:'已生成'});
 const text=nodes(dialog).find(n=>n.tag==='textarea');text.value='正在修改的文案';text.oninput();
 await nodes(dialog).find(n=>n.textContent==='检查空间连接').onclick();assert.equal(text.value,'正在修改的文案');
 await nodes(dialog).find(n=>n.textContent==='发布到空间').onclick();assert.equal(text.value,'正在修改的文案');assert.equal(calls.length,1);
 text.value='';text.oninput();assert(nodes(dialog).find(n=>n.textContent==='保存文案').disabled);
 text.value='新写的文案';text.oninput();assert.equal(nodes(dialog).find(n=>n.textContent==='发布到空间').disabled,false);
}
console.log('草稿编辑、取消发布与按钮联动通过');

// 看过历史试画后，键盘打开的仍是当前图片和对应说明。
{
 const html=readFileSync(new URL('../webui/character.html',import.meta.url),'utf8');
 const elements={},$=id=>elements[id]??=new Element(id);
 const handlers=html.slice(html.indexOf("$('trial-image').onclick"),html.indexOf('await maibot.ready'));
 const enlarge=new Function('$','trialResult',html.slice(html.indexOf('function trialInfo'),html.indexOf('function trialHistory'))+handlers+';return enlargeTrial')($,{image:'current',trial_prompt:'新图'});
 for(const key of ['Enter',' ']){
  if(key===' ')enlarge({image:'old',trial_prompt:'旧图'});
  $('trial-dialog').open=false;
  $('trial-image').onkeydown({key,preventDefault(){}});
  assert($('trial-dialog').open);
  assert.equal($('trial-large').src,'data:image/jpeg;base64,current');
  assert.equal($('largeText').textContent.trim(),'新图');
 }
}
console.log('键盘查看当前试画与提示词通过');

{
 const overview=readFileSync(new URL('../webui/overview.html',import.meta.url),'utf8').replace(/\r\n/g,'\n');
 const code=overview.slice(overview.indexOf('function paintShares('),overview.indexOf("let chosenPlace="));
 const ui={},get=id=>ui[id]??={querySelectorAll:()=>[]};
 let page;
 const paint=new Function('$','esc','maibot',code+';return paintShares')(get,String,{navigate:id=>{page=id}});
 for(const configured of [false,true]){
  paint({share_settings:{mode:'自然交流',configured,memory_enabled:configured},share_summary:[]});
  assert(ui.shareSummary.innerHTML.includes('交流与提醒聊天流'));
  assert.equal(ui.shareSummary.innerHTML.includes('原生记忆连接'),!configured);
  assert(ui.shareSettings.hidden&&ui.shareFooter.hidden&&ui.shareContext.hidden);
  assert.equal(ui.shareSummary.innerHTML.includes('undefined'),false);
  assert.equal(ui.shareMode.textContent,configured?'待添加交流对象':'主动交流未开启');
  assert.equal(ui.shareSummary.innerHTML.includes('启用主动交流'),!configured);
  ui.openProfiles.onclick();assert.equal(page,'anniversaries');
 }
 const row={session:'a',session_name:'小满',session_detail:'私聊',sent:1,limit:4,pending:[],
  share_mood:{sent_at:'2026-12-14T10:44',sent_text:'小纸花',share_reason:'想起上次的折纸',expectation:'随手分享',response:'像在伸懒腰'}};
 const data={share_settings:{interval:60},share_summary:[row]};
 ui.shareSummary.children=[];
 paint(data);
 assert(ui.shareSummary.innerHTML.includes('class="share-quote">小纸花'));
 assert(ui.shareSummary.innerHTML.includes('对方的回应</b>像在伸懒腰'));
 assert(ui.shareSummary.innerHTML.includes('为什么分享'));
 ui.shareSummary.querySelectorAll=selector=>selector==='.share-reason[open]'?
  [{dataset:{key:JSON.stringify(['a','2026-12-14T10:44'])}}]:[];
 paint(data);
 assert.match(ui.shareSummary.innerHTML,/class="share-reason" [^>]* open>/);
 row.share_mood.sent_at='2026-12-14T12:00';
 paint(data);
 assert.doesNotMatch(ui.shareSummary.innerHTML,/class="share-reason" [^>]* open>/);
}
{
 const box=new Element('div'),calls=[];
 const document={createElement:tag=>Object.assign(new Element(tag),{dataset:{}})};
 const draw=new Function('$','document','data','canLeave','run','reviewed','refresh','message',
  source('profileOverview')+';return profileOverview')(()=>box,document,{memory_enabled:true},()=>true,work=>work(),
  async(action,args)=>{calls.push([action,args]);return true},async id=>calls.push(id),()=>{});
 const row={id:'sample',name:'小云',person_id:'person',interaction:{familiarity:90,trust:90,closeness:85},intimacy:3,
  relationship_reason:'已确认关系',review_state:{checked:'2026-04-01T08:15:00'},next_review:'2026-04-08T08:15:00'};
 draw(row);
 assert(nodes(box).some(n=>n.textContent.includes('2026-04-08 08:15')));
 await nodes(box).find(n=>n.textContent==='重新判断关系').onclick();
 assert.deepEqual(calls,[['recheck',{profile_id:'sample'}],'sample']);
 draw({...row,intimacy_mode:'manual'});
 assert(!nodes(box).some(n=>n.textContent.includes('复核')||n.textContent==='重新判断关系'));
}
console.log('主动交流引导、人物复核入口与手动档案隔离通过');

{
 const html=readFileSync(new URL('../webui/overview.html',import.meta.url),'utf8').replace(/\r\n/g,'\n');
 const source=html.slice(html.indexOf('function paintCircle('),html.indexOf('function paintWallet('));
 assert.match(html,/<section id="circlePanel" aria-labelledby="circleTitle">/);
 assert.match(html,/<p id="circleEmpty"[^>]*>生活圈里还没有熟面孔/);
 const ui={circlePanel:{},circleEmpty:{hidden:true},circleList:{children:[],toggleAttribute(key,value){this[key]=value}},
  circleMore:{setAttribute(key,value){this[key]=value},getAttribute(key){return this[key]}}};
 const paint=new Function('document',html.match(/^const \$=id=>.*$/m)[0]+'\n'+source+';return paintCircle')({
  getElementById:id=>ui[id]});
 const rows=Array.from({length:4},(_,i)=>({id:String(i),place:'书屋',name:'读者<小禾>',role:'熟面孔',visits:[
  {at:'2026-05-04T12:38',text:'上次的书还了回来',first:false},
  {at:'2026-05-01T11:10',text:'借走了《旅程》',first:true}]}));
 const list=ui.circleList, more=ui.circleMore;
 function render(data){
  list.children=data.map(()=>({}));
  paint(data,key=>key==='相遇1'?'open':'');
 }
 render([]);
 assert(!ui.circlePanel.hidden&&!ui.circleEmpty.hidden&&more.hidden&&!list.innerHTML);
 render(rows.slice(0,1));
 assert(ui.circleEmpty.hidden&&more.hidden&&list.innerHTML.includes('读者'));
 render(rows);
 assert(ui.circleEmpty.hidden&&!more.hidden&&list.children[3].hidden);
 assert(list.innerHTML.includes('读者&lt;小禾&gt;')&&!list.innerHTML.includes('<小禾>'));
 assert.match(list.innerHTML,/初识 · 05-01 11:10.*最近一次 · 05-04 12:38/);
 assert.equal(list.innerHTML.match(/class="circle-person" open>/g).length,1);
 more.onclick();
 render(rows);
 assert(!list.children[3].hidden&&list['data-all']);
 more.onclick();
 assert(list.children[3].hidden);
 render(rows.slice(0,2));
 assert(more.hidden&&!list['data-all']);
 render([]);
 assert(!ui.circlePanel.hidden&&!ui.circleEmpty.hidden&&more.hidden&&!list.innerHTML);
}
console.log('生活圈空态、来往顺序、文字转义和刷新后保留展开状态通过');
