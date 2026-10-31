import{_ as c,g as pe,s as ve,q as xe,p as Te,a as be,b as we,c as ut,d as _e,l as st,j as De,i as Ce,z as Se,u as Ee}from"./mermaid.core-BHDreTZ_.js";import{gp as X,mp as Me}from"./index-BdRELP8D.js";import{g as Vt}from"./vendor-react-BVf99a5S.js";import{s as vt}from"./transform-DHYKUGD_.js";import{t as Ie,q as Ae,u as Fe,l as Le,v as Ye,x as jt,y as Zt,z as Oe,D as We,E as Ve,F as ze,G as Pe,H as Re,I as Ne,J as Qt,K as Kt,M as Jt,N as te,O as ee}from"./vendor-charts-CCSJEsCM.js";import"./isEmpty-D5ZSUyGg.js";import"./isObjectLike-dcyfMnW4.js";import"./vendor-icons-q-e_Nhbb.js";import"./vendor-i18n-DLtjfFSk.js";import"./vendor-editor-D_O6l9Sb.js";function $e(t){return t}var Tt=1,It=2,Ft=3,xt=4,re=1e-6;function Be(t){return"translate("+t+",0)"}function He(t){return"translate(0,"+t+")"}function qe(t){return i=>+t(i)}function Ge(t,i){return i=Math.max(0,t.bandwidth()-i*2)/2,t.round()&&(i=Math.round(i)),s=>+t(s)+i}function Xe(){return!this.__axis}function le(t,i){var s=[],n=null,a=null,h=6,u=6,v=3,D=typeof window<"u"&&window.devicePixelRatio>1?0:.5,E=t===Tt||t===xt?-1:1,g=t===xt||t===It?"x":"y",L=t===Tt||t===Ft?Be:He;function C(w){var H=n??(i.ticks?i.ticks.apply(i,s):i.domain()),I=a??(i.tickFormat?i.tickFormat.apply(i,s):$e),_=Math.max(h,0)+v,M=i.range(),O=+M[0]+D,W=+M[M.length-1]+D,P=(i.bandwidth?Ge:qe)(i.copy(),D),R=w.selection?w.selection():w,q=R.selectAll(".domain").data([null]),z=R.selectAll(".tick").data(H,i).order(),N=z.exit(),k=z.enter().append("g").attr("class","tick"),T=z.select("line"),b=z.select("text");q=q.merge(q.enter().insert("path",".tick").attr("class","domain").attr("stroke","currentColor")),z=z.merge(k),T=T.merge(k.append("line").attr("stroke","currentColor").attr(g+"2",E*h)),b=b.merge(k.append("text").attr("fill","currentColor").attr(g,E*_).attr("dy",t===Tt?"0em":t===Ft?"0.71em":"0.32em")),w!==R&&(q=q.transition(w),z=z.transition(w),T=T.transition(w),b=b.transition(w),N=N.transition(w).attr("opacity",re).attr("transform",function(y){return isFinite(y=P(y))?L(y+D):this.getAttribute("transform")}),k.attr("opacity",re).attr("transform",function(y){var m=this.parentNode.__axis;return L((m&&isFinite(m=m(y))?m:P(y))+D)})),N.remove(),q.attr("d",t===xt||t===It?u?"M"+E*u+","+O+"H"+D+"V"+W+"H"+E*u:"M"+D+","+O+"V"+W:u?"M"+O+","+E*u+"V"+D+"H"+W+"V"+E*u:"M"+O+","+D+"H"+W),z.attr("opacity",1).attr("transform",function(y){return L(P(y)+D)}),T.attr(g+"2",E*h),b.attr(g,E*_).text(I),R.filter(Xe).attr("fill","none").attr("font-size",10).attr("font-family","sans-serif").attr("text-anchor",t===It?"start":t===xt?"end":"middle"),R.each(function(){this.__axis=P})}return C.scale=function(w){return arguments.length?(i=w,C):i},C.ticks=function(){return s=Array.from(arguments),C},C.tickArguments=function(w){return arguments.length?(s=w==null?[]:Array.from(w),C):s.slice()},C.tickValues=function(w){return arguments.length?(n=w==null?null:Array.from(w),C):n&&n.slice()},C.tickFormat=function(w){return arguments.length?(a=w,C):a},C.tickSize=function(w){return arguments.length?(h=u=+w,C):h},C.tickSizeInner=function(w){return arguments.length?(h=+w,C):h},C.tickSizeOuter=function(w){return arguments.length?(u=+w,C):u},C.tickPadding=function(w){return arguments.length?(v=+w,C):v},C.offset=function(w){return arguments.length?(D=+w,C):D},C}function Ue(t){return le(Tt,t)}function je(t){return le(Ft,t)}var bt={exports:{}},Ze=bt.exports,ie;function Qe(){return ie||(ie=1,(function(t,i){(function(s,n){t.exports=n()})(Ze,(function(){var s="day";return function(n,a,h){var u=function(E){return E.add(4-E.isoWeekday(),s)},v=a.prototype;v.isoWeekYear=function(){return u(this).year()},v.isoWeek=function(E){if(!this.$utils().u(E))return this.add(7*(E-this.isoWeek()),s);var g,L,C,w,H=u(this),I=(g=this.isoWeekYear(),L=this.$u,C=(L?h.utc:h)().year(g).startOf("year"),w=4-C.isoWeekday(),C.isoWeekday()>4&&(w+=7),C.add(w,s));return H.diff(I,"week")+1},v.isoWeekday=function(E){return this.$utils().u(E)?this.day()||7:this.day(this.day()%7?E:E-7)};var D=v.startOf;v.startOf=function(E,g){var L=this.$utils(),C=!!L.u(g)||g;return L.p(E)==="isoweek"?C?this.date(this.date()-(this.isoWeekday()-1)).startOf("day"):this.date(this.date()-1-(this.isoWeekday()-1)+7).endOf("day"):D.bind(this)(E,g)}}}))})(bt)),bt.exports}var Ke=Qe();const Je=Vt(Ke);var wt={exports:{}},tr=wt.exports,ne;function er(){return ne||(ne=1,(function(t,i){(function(s,n){t.exports=n()})(tr,(function(){var s={LTS:"h:mm:ss A",LT:"h:mm A",L:"MM/DD/YYYY",LL:"MMMM D, YYYY",LLL:"MMMM D, YYYY h:mm A",LLLL:"dddd, MMMM D, YYYY h:mm A"},n=/(\[[^[]*\])|([-_:/.,()\s]+)|(A|a|Q|YYYY|YY?|ww?|MM?M?M?|Do|DD?|hh?|HH?|mm?|ss?|S{1,3}|z|ZZ?)/g,a=/\d/,h=/\d\d/,u=/\d\d?/,v=/\d*[^-_:/,()\s\d]+/,D={},E=function(_){return(_=+_)+(_>68?1900:2e3)},g=function(_){return function(M){this[_]=+M}},L=[/[+-]\d\d:?(\d\d)?|Z/,function(_){(this.zone||(this.zone={})).offset=(function(M){if(!M||M==="Z")return 0;var O=M.match(/([+-]|\d\d)/g),W=60*O[1]+(+O[2]||0);return W===0?0:O[0]==="+"?-W:W})(_)}],C=function(_){var M=D[_];return M&&(M.indexOf?M:M.s.concat(M.f))},w=function(_,M){var O,W=D.meridiem;if(W){for(var P=1;P<=24;P+=1)if(_.indexOf(W(P,0,M))>-1){O=P>12;break}}else O=_===(M?"pm":"PM");return O},H={A:[v,function(_){this.afternoon=w(_,!1)}],a:[v,function(_){this.afternoon=w(_,!0)}],Q:[a,function(_){this.month=3*(_-1)+1}],S:[a,function(_){this.milliseconds=100*+_}],SS:[h,function(_){this.milliseconds=10*+_}],SSS:[/\d{3}/,function(_){this.milliseconds=+_}],s:[u,g("seconds")],ss:[u,g("seconds")],m:[u,g("minutes")],mm:[u,g("minutes")],H:[u,g("hours")],h:[u,g("hours")],HH:[u,g("hours")],hh:[u,g("hours")],D:[u,g("day")],DD:[h,g("day")],Do:[v,function(_){var M=D.ordinal,O=_.match(/\d+/);if(this.day=O[0],M)for(var W=1;W<=31;W+=1)M(W).replace(/\[|\]/g,"")===_&&(this.day=W)}],w:[u,g("week")],ww:[h,g("week")],M:[u,g("month")],MM:[h,g("month")],MMM:[v,function(_){var M=C("months"),O=(C("monthsShort")||M.map((function(W){return W.slice(0,3)}))).indexOf(_)+1;if(O<1)throw new Error;this.month=O%12||O}],MMMM:[v,function(_){var M=C("months").indexOf(_)+1;if(M<1)throw new Error;this.month=M%12||M}],Y:[/[+-]?\d+/,g("year")],YY:[h,function(_){this.year=E(_)}],YYYY:[/\d{4}/,g("year")],Z:L,ZZ:L};function I(_){var M,O;M=_,O=D&&D.formats;for(var W=(_=M.replace(/(\[[^\]]+])|(LTS?|l{1,4}|L{1,4})/g,(function(T,b,y){var m=y&&y.toUpperCase();return b||O[y]||s[y]||O[m].replace(/(\[[^\]]+])|(MMMM|MM|DD|dddd)/g,(function(o,l,d){return l||d.slice(1)}))}))).match(n),P=W.length,R=0;R<P;R+=1){var q=W[R],z=H[q],N=z&&z[0],k=z&&z[1];W[R]=k?{regex:N,parser:k}:q.replace(/^\[|\]$/g,"")}return function(T){for(var b={},y=0,m=0;y<P;y+=1){var o=W[y];if(typeof o=="string")m+=o.length;else{var l=o.regex,d=o.parser,f=T.slice(m),x=l.exec(f)[0];d.call(b,x),T=T.replace(x,"")}}return(function(r){var V=r.afternoon;if(V!==void 0){var e=r.hours;V?e<12&&(r.hours+=12):e===12&&(r.hours=0),delete r.afternoon}})(b),b}}return function(_,M,O){O.p.customParseFormat=!0,_&&_.parseTwoDigitYear&&(E=_.parseTwoDigitYear);var W=M.prototype,P=W.parse;W.parse=function(R){var q=R.date,z=R.utc,N=R.args;this.$u=z;var k=N[1];if(typeof k=="string"){var T=N[2]===!0,b=N[3]===!0,y=T||b,m=N[2];b&&(m=N[2]),D=this.$locale(),!T&&m&&(D=O.Ls[m]),this.$d=(function(f,x,r,V){try{if(["x","X"].indexOf(x)>-1)return new Date((x==="X"?1e3:1)*f);var e=I(x)(f),p=e.year,Y=e.month,F=e.day,A=e.hours,G=e.minutes,S=e.seconds,Q=e.milliseconds,rt=e.zone,ot=e.week,ht=new Date,mt=F||(p||Y?1:ht.getDate()),ct=p||ht.getFullYear(),$=0;p&&!Y||($=Y>0?Y-1:ht.getMonth());var Z,U=A||0,nt=G||0,K=S||0,it=Q||0;return rt?new Date(Date.UTC(ct,$,mt,U,nt,K,it+60*rt.offset*1e3)):r?new Date(Date.UTC(ct,$,mt,U,nt,K,it)):(Z=new Date(ct,$,mt,U,nt,K,it),ot&&(Z=V(Z).week(ot).toDate()),Z)}catch{return new Date("")}})(q,k,z,O),this.init(),m&&m!==!0&&(this.$L=this.locale(m).$L),y&&q!=this.format(k)&&(this.$d=new Date("")),D={}}else if(k instanceof Array)for(var o=k.length,l=1;l<=o;l+=1){N[1]=k[l-1];var d=O.apply(this,N);if(d.isValid()){this.$d=d.$d,this.$L=d.$L,this.init();break}l===o&&(this.$d=new Date(""))}else P.call(this,R)}}}))})(wt)),wt.exports}var rr=er();const ir=Vt(rr);var _t={exports:{}},nr=_t.exports,se;function sr(){return se||(se=1,(function(t,i){(function(s,n){t.exports=n()})(nr,(function(){return function(s,n){var a=n.prototype,h=a.format;a.format=function(u){var v=this,D=this.$locale();if(!this.isValid())return h.bind(this)(u);var E=this.$utils(),g=(u||"YYYY-MM-DDTHH:mm:ssZ").replace(/\[([^\]]+)]|Q|wo|ww|w|WW|W|zzz|z|gggg|GGGG|Do|X|x|k{1,2}|S/g,(function(L){switch(L){case"Q":return Math.ceil((v.$M+1)/3);case"Do":return D.ordinal(v.$D);case"gggg":return v.weekYear();case"GGGG":return v.isoWeekYear();case"wo":return D.ordinal(v.week(),"W");case"w":case"ww":return E.s(v.week(),L==="w"?1:2,"0");case"W":case"WW":return E.s(v.isoWeek(),L==="W"?1:2,"0");case"k":case"kk":return E.s(String(v.$H===0?24:v.$H),L==="k"?1:2,"0");case"X":return Math.floor(v.$d.getTime()/1e3);case"x":return v.$d.getTime();case"z":return"["+v.offsetName()+"]";case"zzz":return"["+v.offsetName("long")+"]";default:return L}}));return h.bind(this)(g)}}}))})(_t)),_t.exports}var ar=sr();const or=Vt(ar);var Lt=(function(){var t=c(function(m,o,l,d){for(l=l||{},d=m.length;d--;l[m[d]]=o);return l},"o"),i=[6,8,10,12,13,14,15,16,17,18,20,21,22,23,24,25,26,27,28,29,30,31,33,35,36,38,40],s=[1,26],n=[1,27],a=[1,28],h=[1,29],u=[1,30],v=[1,31],D=[1,32],E=[1,33],g=[1,34],L=[1,9],C=[1,10],w=[1,11],H=[1,12],I=[1,13],_=[1,14],M=[1,15],O=[1,16],W=[1,19],P=[1,20],R=[1,21],q=[1,22],z=[1,23],N=[1,25],k=[1,35],T={trace:c(function(){},"trace"),yy:{},symbols_:{error:2,start:3,gantt:4,document:5,EOF:6,line:7,SPACE:8,statement:9,NL:10,weekday:11,weekday_monday:12,weekday_tuesday:13,weekday_wednesday:14,weekday_thursday:15,weekday_friday:16,weekday_saturday:17,weekday_sunday:18,weekend:19,weekend_friday:20,weekend_saturday:21,dateFormat:22,inclusiveEndDates:23,topAxis:24,axisFormat:25,tickInterval:26,excludes:27,includes:28,todayMarker:29,title:30,acc_title:31,acc_title_value:32,acc_descr:33,acc_descr_value:34,acc_descr_multiline_value:35,section:36,clickStatement:37,taskTxt:38,taskData:39,click:40,callbackname:41,callbackargs:42,href:43,clickStatementDebug:44,$accept:0,$end:1},terminals_:{2:"error",4:"gantt",6:"EOF",8:"SPACE",10:"NL",12:"weekday_monday",13:"weekday_tuesday",14:"weekday_wednesday",15:"weekday_thursday",16:"weekday_friday",17:"weekday_saturday",18:"weekday_sunday",20:"weekend_friday",21:"weekend_saturday",22:"dateFormat",23:"inclusiveEndDates",24:"topAxis",25:"axisFormat",26:"tickInterval",27:"excludes",28:"includes",29:"todayMarker",30:"title",31:"acc_title",32:"acc_title_value",33:"acc_descr",34:"acc_descr_value",35:"acc_descr_multiline_value",36:"section",38:"taskTxt",39:"taskData",40:"click",41:"callbackname",42:"callbackargs",43:"href"},productions_:[0,[3,3],[5,0],[5,2],[7,2],[7,1],[7,1],[7,1],[11,1],[11,1],[11,1],[11,1],[11,1],[11,1],[11,1],[19,1],[19,1],[9,1],[9,1],[9,1],[9,1],[9,1],[9,1],[9,1],[9,1],[9,1],[9,1],[9,1],[9,2],[9,2],[9,1],[9,1],[9,1],[9,2],[37,2],[37,3],[37,3],[37,4],[37,3],[37,4],[37,2],[44,2],[44,3],[44,3],[44,4],[44,3],[44,4],[44,2]],performAction:c(function(o,l,d,f,x,r,V){var e=r.length-1;switch(x){case 1:return r[e-1];case 2:this.$=[];break;case 3:r[e-1].push(r[e]),this.$=r[e-1];break;case 4:case 5:this.$=r[e];break;case 6:case 7:this.$=[];break;case 8:f.setWeekday("monday");break;case 9:f.setWeekday("tuesday");break;case 10:f.setWeekday("wednesday");break;case 11:f.setWeekday("thursday");break;case 12:f.setWeekday("friday");break;case 13:f.setWeekday("saturday");break;case 14:f.setWeekday("sunday");break;case 15:f.setWeekend("friday");break;case 16:f.setWeekend("saturday");break;case 17:f.setDateFormat(r[e].substr(11)),this.$=r[e].substr(11);break;case 18:f.enableInclusiveEndDates(),this.$=r[e].substr(18);break;case 19:f.TopAxis(),this.$=r[e].substr(8);break;case 20:f.setAxisFormat(r[e].substr(11)),this.$=r[e].substr(11);break;case 21:f.setTickInterval(r[e].substr(13)),this.$=r[e].substr(13);break;case 22:f.setExcludes(r[e].substr(9)),this.$=r[e].substr(9);break;case 23:f.setIncludes(r[e].substr(9)),this.$=r[e].substr(9);break;case 24:f.setTodayMarker(r[e].substr(12)),this.$=r[e].substr(12);break;case 27:f.setDiagramTitle(r[e].substr(6)),this.$=r[e].substr(6);break;case 28:this.$=r[e].trim(),f.setAccTitle(this.$);break;case 29:case 30:this.$=r[e].trim(),f.setAccDescription(this.$);break;case 31:f.addSection(r[e].substr(8)),this.$=r[e].substr(8);break;case 33:f.addTask(r[e-1],r[e]),this.$="task";break;case 34:this.$=r[e-1],f.setClickEvent(r[e-1],r[e],null);break;case 35:this.$=r[e-2],f.setClickEvent(r[e-2],r[e-1],r[e]);break;case 36:this.$=r[e-2],f.setClickEvent(r[e-2],r[e-1],null),f.setLink(r[e-2],r[e]);break;case 37:this.$=r[e-3],f.setClickEvent(r[e-3],r[e-2],r[e-1]),f.setLink(r[e-3],r[e]);break;case 38:this.$=r[e-2],f.setClickEvent(r[e-2],r[e],null),f.setLink(r[e-2],r[e-1]);break;case 39:this.$=r[e-3],f.setClickEvent(r[e-3],r[e-1],r[e]),f.setLink(r[e-3],r[e-2]);break;case 40:this.$=r[e-1],f.setLink(r[e-1],r[e]);break;case 41:case 47:this.$=r[e-1]+" "+r[e];break;case 42:case 43:case 45:this.$=r[e-2]+" "+r[e-1]+" "+r[e];break;case 44:case 46:this.$=r[e-3]+" "+r[e-2]+" "+r[e-1]+" "+r[e];break}},"anonymous"),table:[{3:1,4:[1,2]},{1:[3]},t(i,[2,2],{5:3}),{6:[1,4],7:5,8:[1,6],9:7,10:[1,8],11:17,12:s,13:n,14:a,15:h,16:u,17:v,18:D,19:18,20:E,21:g,22:L,23:C,24:w,25:H,26:I,27:_,28:M,29:O,30:W,31:P,33:R,35:q,36:z,37:24,38:N,40:k},t(i,[2,7],{1:[2,1]}),t(i,[2,3]),{9:36,11:17,12:s,13:n,14:a,15:h,16:u,17:v,18:D,19:18,20:E,21:g,22:L,23:C,24:w,25:H,26:I,27:_,28:M,29:O,30:W,31:P,33:R,35:q,36:z,37:24,38:N,40:k},t(i,[2,5]),t(i,[2,6]),t(i,[2,17]),t(i,[2,18]),t(i,[2,19]),t(i,[2,20]),t(i,[2,21]),t(i,[2,22]),t(i,[2,23]),t(i,[2,24]),t(i,[2,25]),t(i,[2,26]),t(i,[2,27]),{32:[1,37]},{34:[1,38]},t(i,[2,30]),t(i,[2,31]),t(i,[2,32]),{39:[1,39]},t(i,[2,8]),t(i,[2,9]),t(i,[2,10]),t(i,[2,11]),t(i,[2,12]),t(i,[2,13]),t(i,[2,14]),t(i,[2,15]),t(i,[2,16]),{41:[1,40],43:[1,41]},t(i,[2,4]),t(i,[2,28]),t(i,[2,29]),t(i,[2,33]),t(i,[2,34],{42:[1,42],43:[1,43]}),t(i,[2,40],{41:[1,44]}),t(i,[2,35],{43:[1,45]}),t(i,[2,36]),t(i,[2,38],{42:[1,46]}),t(i,[2,37]),t(i,[2,39])],defaultActions:{},parseError:c(function(o,l){if(l.recoverable)this.trace(o);else{var d=new Error(o);throw d.hash=l,d}},"parseError"),parse:c(function(o){var l=this,d=[0],f=[],x=[null],r=[],V=this.table,e="",p=0,Y=0,F=2,A=1,G=r.slice.call(arguments,1),S=Object.create(this.lexer),Q={yy:{}};for(var rt in this.yy)Object.prototype.hasOwnProperty.call(this.yy,rt)&&(Q.yy[rt]=this.yy[rt]);S.setInput(o,Q.yy),Q.yy.lexer=S,Q.yy.parser=this,typeof S.yylloc>"u"&&(S.yylloc={});var ot=S.yylloc;r.push(ot);var ht=S.options&&S.options.ranges;typeof Q.yy.parseError=="function"?this.parseError=Q.yy.parseError:this.parseError=Object.getPrototypeOf(this).parseError;function mt(j){d.length=d.length-2*j,x.length=x.length-j,r.length=r.length-j}c(mt,"popStack");function ct(){var j;return j=f.pop()||S.lex()||A,typeof j!="number"&&(j instanceof Array&&(f=j,j=f.pop()),j=l.symbols_[j]||j),j}c(ct,"lex");for(var $,Z,U,nt,K={},it,J,Ut,pt;;){if(Z=d[d.length-1],this.defaultActions[Z]?U=this.defaultActions[Z]:(($===null||typeof $>"u")&&($=ct()),U=V[Z]&&V[Z][$]),typeof U>"u"||!U.length||!U[0]){var Mt="";pt=[];for(it in V[Z])this.terminals_[it]&&it>F&&pt.push("'"+this.terminals_[it]+"'");S.showPosition?Mt="Parse error on line "+(p+1)+`:
`+S.showPosition()+`
Expecting `+pt.join(", ")+", got '"+(this.terminals_[$]||$)+"'":Mt="Parse error on line "+(p+1)+": Unexpected "+($==A?"end of input":"'"+(this.terminals_[$]||$)+"'"),this.parseError(Mt,{text:S.match,token:this.terminals_[$]||$,line:S.yylineno,loc:ot,expected:pt})}if(U[0]instanceof Array&&U.length>1)throw new Error("Parse Error: multiple actions possible at state: "+Z+", token: "+$);switch(U[0]){case 1:d.push($),x.push(S.yytext),r.push(S.yylloc),d.push(U[1]),$=null,Y=S.yyleng,e=S.yytext,p=S.yylineno,ot=S.yylloc;break;case 2:if(J=this.productions_[U[1]][1],K.$=x[x.length-J],K._$={first_line:r[r.length-(J||1)].first_line,last_line:r[r.length-1].last_line,first_column:r[r.length-(J||1)].first_column,last_column:r[r.length-1].last_column},ht&&(K._$.range=[r[r.length-(J||1)].range[0],r[r.length-1].range[1]]),nt=this.performAction.apply(K,[e,Y,p,Q.yy,U[1],x,r].concat(G)),typeof nt<"u")return nt;J&&(d=d.slice(0,-1*J*2),x=x.slice(0,-1*J),r=r.slice(0,-1*J)),d.push(this.productions_[U[1]][0]),x.push(K.$),r.push(K._$),Ut=V[d[d.length-2]][d[d.length-1]],d.push(Ut);break;case 3:return!0}}return!0},"parse")},b=(function(){var m={EOF:1,parseError:c(function(l,d){if(this.yy.parser)this.yy.parser.parseError(l,d);else throw new Error(l)},"parseError"),setInput:c(function(o,l){return this.yy=l||this.yy||{},this._input=o,this._more=this._backtrack=this.done=!1,this.yylineno=this.yyleng=0,this.yytext=this.matched=this.match="",this.conditionStack=["INITIAL"],this.yylloc={first_line:1,first_column:0,last_line:1,last_column:0},this.options.ranges&&(this.yylloc.range=[0,0]),this.offset=0,this},"setInput"),input:c(function(){var o=this._input[0];this.yytext+=o,this.yyleng++,this.offset++,this.match+=o,this.matched+=o;var l=o.match(/(?:\r\n?|\n).*/g);return l?(this.yylineno++,this.yylloc.last_line++):this.yylloc.last_column++,this.options.ranges&&this.yylloc.range[1]++,this._input=this._input.slice(1),o},"input"),unput:c(function(o){var l=o.length,d=o.split(/(?:\r\n?|\n)/g);this._input=o+this._input,this.yytext=this.yytext.substr(0,this.yytext.length-l),this.offset-=l;var f=this.match.split(/(?:\r\n?|\n)/g);this.match=this.match.substr(0,this.match.length-1),this.matched=this.matched.substr(0,this.matched.length-1),d.length-1&&(this.yylineno-=d.length-1);var x=this.yylloc.range;return this.yylloc={first_line:this.yylloc.first_line,last_line:this.yylineno+1,first_column:this.yylloc.first_column,last_column:d?(d.length===f.length?this.yylloc.first_column:0)+f[f.length-d.length].length-d[0].length:this.yylloc.first_column-l},this.options.ranges&&(this.yylloc.range=[x[0],x[0]+this.yyleng-l]),this.yyleng=this.yytext.length,this},"unput"),more:c(function(){return this._more=!0,this},"more"),reject:c(function(){if(this.options.backtrack_lexer)this._backtrack=!0;else return this.parseError("Lexical error on line "+(this.yylineno+1)+`. You can only invoke reject() in the lexer when the lexer is of the backtracking persuasion (options.backtrack_lexer = true).
`+this.showPosition(),{text:"",token:null,line:this.yylineno});return this},"reject"),less:c(function(o){this.unput(this.match.slice(o))},"less"),pastInput:c(function(){var o=this.matched.substr(0,this.matched.length-this.match.length);return(o.length>20?"...":"")+o.substr(-20).replace(/\n/g,"")},"pastInput"),upcomingInput:c(function(){var o=this.match;return o.length<20&&(o+=this._input.substr(0,20-o.length)),(o.substr(0,20)+(o.length>20?"...":"")).replace(/\n/g,"")},"upcomingInput"),showPosition:c(function(){var o=this.pastInput(),l=new Array(o.length+1).join("-");return o+this.upcomingInput()+`
`+l+"^"},"showPosition"),test_match:c(function(o,l){var d,f,x;if(this.options.backtrack_lexer&&(x={yylineno:this.yylineno,yylloc:{first_line:this.yylloc.first_line,last_line:this.last_line,first_column:this.yylloc.first_column,last_column:this.yylloc.last_column},yytext:this.yytext,match:this.match,matches:this.matches,matched:this.matched,yyleng:this.yyleng,offset:this.offset,_more:this._more,_input:this._input,yy:this.yy,conditionStack:this.conditionStack.slice(0),done:this.done},this.options.ranges&&(x.yylloc.range=this.yylloc.range.slice(0))),f=o[0].match(/(?:\r\n?|\n).*/g),f&&(this.yylineno+=f.length),this.yylloc={first_line:this.yylloc.last_line,last_line:this.yylineno+1,first_column:this.yylloc.last_column,last_column:f?f[f.length-1].length-f[f.length-1].match(/\r?\n?/)[0].length:this.yylloc.last_column+o[0].length},this.yytext+=o[0],this.match+=o[0],this.matches=o,this.yyleng=this.yytext.length,this.options.ranges&&(this.yylloc.range=[this.offset,this.offset+=this.yyleng]),this._more=!1,this._backtrack=!1,this._input=this._input.slice(o[0].length),this.matched+=o[0],d=this.performAction.call(this,this.yy,this,l,this.conditionStack[this.conditionStack.length-1]),this.done&&this._input&&(this.done=!1),d)return d;if(this._backtrack){for(var r in x)this[r]=x[r];return!1}return!1},"test_match"),next:c(function(){if(this.done)return this.EOF;this._input||(this.done=!0);var o,l,d,f;this._more||(this.yytext="",this.match="");for(var x=this._currentRules(),r=0;r<x.length;r++)if(d=this._input.match(this.rules[x[r]]),d&&(!l||d[0].length>l[0].length)){if(l=d,f=r,this.options.backtrack_lexer){if(o=this.test_match(d,x[r]),o!==!1)return o;if(this._backtrack){l=!1;continue}else return!1}else if(!this.options.flex)break}return l?(o=this.test_match(l,x[f]),o!==!1?o:!1):this._input===""?this.EOF:this.parseError("Lexical error on line "+(this.yylineno+1)+`. Unrecognized text.
`+this.showPosition(),{text:"",token:null,line:this.yylineno})},"next"),lex:c(function(){var l=this.next();return l||this.lex()},"lex"),begin:c(function(l){this.conditionStack.push(l)},"begin"),popState:c(function(){var l=this.conditionStack.length-1;return l>0?this.conditionStack.pop():this.conditionStack[0]},"popState"),_currentRules:c(function(){return this.conditionStack.length&&this.conditionStack[this.conditionStack.length-1]?this.conditions[this.conditionStack[this.conditionStack.length-1]].rules:this.conditions.INITIAL.rules},"_currentRules"),topState:c(function(l){return l=this.conditionStack.length-1-Math.abs(l||0),l>=0?this.conditionStack[l]:"INITIAL"},"topState"),pushState:c(function(l){this.begin(l)},"pushState"),stateStackSize:c(function(){return this.conditionStack.length},"stateStackSize"),options:{"case-insensitive":!0},performAction:c(function(l,d,f,x){switch(f){case 0:return this.begin("open_directive"),"open_directive";case 1:return this.begin("acc_title"),31;case 2:return this.popState(),"acc_title_value";case 3:return this.begin("acc_descr"),33;case 4:return this.popState(),"acc_descr_value";case 5:this.begin("acc_descr_multiline");break;case 6:this.popState();break;case 7:return"acc_descr_multiline_value";case 8:break;case 9:break;case 10:break;case 11:return 10;case 12:break;case 13:break;case 14:this.begin("href");break;case 15:this.popState();break;case 16:return 43;case 17:this.begin("callbackname");break;case 18:this.popState();break;case 19:this.popState(),this.begin("callbackargs");break;case 20:return 41;case 21:this.popState();break;case 22:return 42;case 23:this.begin("click");break;case 24:this.popState();break;case 25:return 40;case 26:return 4;case 27:return 22;case 28:return 23;case 29:return 24;case 30:return 25;case 31:return 26;case 32:return 28;case 33:return 27;case 34:return 29;case 35:return 12;case 36:return 13;case 37:return 14;case 38:return 15;case 39:return 16;case 40:return 17;case 41:return 18;case 42:return 20;case 43:return 21;case 44:return"date";case 45:return 30;case 46:return"accDescription";case 47:return 36;case 48:return 38;case 49:return 39;case 50:return":";case 51:return 6;case 52:return"INVALID"}},"anonymous"),rules:[/^(?:%%\{)/i,/^(?:accTitle\s*:\s*)/i,/^(?:(?!\n||)*[^\n]*)/i,/^(?:accDescr\s*:\s*)/i,/^(?:(?!\n||)*[^\n]*)/i,/^(?:accDescr\s*\{\s*)/i,/^(?:[\}])/i,/^(?:[^\}]*)/i,/^(?:%%(?!\{)*[^\n]*)/i,/^(?:[^\}]%%*[^\n]*)/i,/^(?:%%*[^\n]*[\n]*)/i,/^(?:[\n]+)/i,/^(?:\s+)/i,/^(?:%[^\n]*)/i,/^(?:href[\s]+["])/i,/^(?:["])/i,/^(?:[^"]*)/i,/^(?:call[\s]+)/i,/^(?:\([\s]*\))/i,/^(?:\()/i,/^(?:[^(]*)/i,/^(?:\))/i,/^(?:[^)]*)/i,/^(?:click[\s]+)/i,/^(?:[\s\n])/i,/^(?:[^\s\n]*)/i,/^(?:gantt\b)/i,/^(?:dateFormat\s[^#\n;]+)/i,/^(?:inclusiveEndDates\b)/i,/^(?:topAxis\b)/i,/^(?:axisFormat\s[^#\n;]+)/i,/^(?:tickInterval\s[^#\n;]+)/i,/^(?:includes\s[^#\n;]+)/i,/^(?:excludes\s[^#\n;]+)/i,/^(?:todayMarker\s[^\n;]+)/i,/^(?:weekday\s+monday\b)/i,/^(?:weekday\s+tuesday\b)/i,/^(?:weekday\s+wednesday\b)/i,/^(?:weekday\s+thursday\b)/i,/^(?:weekday\s+friday\b)/i,/^(?:weekday\s+saturday\b)/i,/^(?:weekday\s+sunday\b)/i,/^(?:weekend\s+friday\b)/i,/^(?:weekend\s+saturday\b)/i,/^(?:\d\d\d\d-\d\d-\d\d\b)/i,/^(?:title\s[^\n]+)/i,/^(?:accDescription\s[^#\n;]+)/i,/^(?:section\s[^\n]+)/i,/^(?:[^:\n]+)/i,/^(?::[^#\n;]+)/i,/^(?::)/i,/^(?:$)/i,/^(?:.)/i],conditions:{acc_descr_multiline:{rules:[6,7],inclusive:!1},acc_descr:{rules:[4],inclusive:!1},acc_title:{rules:[2],inclusive:!1},callbackargs:{rules:[21,22],inclusive:!1},callbackname:{rules:[18,19,20],inclusive:!1},href:{rules:[15,16],inclusive:!1},click:{rules:[24,25],inclusive:!1},INITIAL:{rules:[0,1,3,5,8,9,10,11,12,13,14,17,23,26,27,28,29,30,31,32,33,34,35,36,37,38,39,40,41,42,43,44,45,46,47,48,49,50,51,52],inclusive:!0}}};return m})();T.lexer=b;function y(){this.yy={}}return c(y,"Parser"),y.prototype=T,T.Parser=y,new y})();Lt.parser=Lt;var cr=Lt;X.extend(Je);X.extend(ir);X.extend(or);var ae={friday:5,saturday:6},tt="",zt="",Pt=void 0,Rt="",kt=[],yt=[],Nt=new Map,$t=[],St=[],ft="",Bt="",ue=["active","done","crit","milestone","vert"],Ht=[],lt="",gt=!1,qt=!1,Gt="sunday",Et="saturday",Yt=0,lr=c(function(){$t=[],St=[],ft="",Ht=[],Dt=0,Wt=void 0,Ct=void 0,B=[],tt="",zt="",Bt="",Pt=void 0,Rt="",kt=[],yt=[],gt=!1,qt=!1,Yt=0,Nt=new Map,lt="",Se(),Gt="sunday",Et="saturday"},"clear"),ur=c(function(t){lt=t},"setDiagramId"),dr=c(function(t){zt=t},"setAxisFormat"),fr=c(function(){return zt},"getAxisFormat"),hr=c(function(t){Pt=t},"setTickInterval"),mr=c(function(){return Pt},"getTickInterval"),kr=c(function(t){Rt=t},"setTodayMarker"),yr=c(function(){return Rt},"getTodayMarker"),gr=c(function(t){tt=t},"setDateFormat"),pr=c(function(){gt=!0},"enableInclusiveEndDates"),vr=c(function(){return gt},"endDatesAreInclusive"),xr=c(function(){qt=!0},"enableTopAxis"),Tr=c(function(){return qt},"topAxisEnabled"),br=c(function(t){Bt=t},"setDisplayMode"),wr=c(function(){return Bt},"getDisplayMode"),_r=c(function(){return tt},"getDateFormat"),Dr=c(function(t){kt=t.toLowerCase().split(/[\s,]+/)},"setIncludes"),Cr=c(function(){return kt},"getIncludes"),Sr=c(function(t){yt=t.toLowerCase().split(/[\s,]+/)},"setExcludes"),Er=c(function(){return yt},"getExcludes"),Mr=c(function(){return Nt},"getLinks"),Ir=c(function(t){ft=t,$t.push(t)},"addSection"),Ar=c(function(){return $t},"getSections"),Fr=c(function(){let t=oe();const i=10;let s=0;for(;!t&&s<i;)t=oe(),s++;return St=B,St},"getTasks"),de=c(function(t,i,s,n){const a=t.format(i.trim()),h=t.format("YYYY-MM-DD");return n.includes(a)||n.includes(h)?!1:s.includes("weekends")&&(t.isoWeekday()===ae[Et]||t.isoWeekday()===ae[Et]+1)||s.includes(t.format("dddd").toLowerCase())?!0:s.includes(a)||s.includes(h)},"isInvalidDate"),Lr=c(function(t){Gt=t},"setWeekday"),Yr=c(function(){return Gt},"getWeekday"),Or=c(function(t){Et=t},"setWeekend"),fe=c(function(t,i,s,n){if(!s.length||t.manualEndTime)return;let a;t.startTime instanceof Date?a=X(t.startTime):a=X(t.startTime,i,!0),a=a.add(1,"d");let h;t.endTime instanceof Date?h=X(t.endTime):h=X(t.endTime,i,!0);const[u,v]=Wr(a,h,i,s,n);t.endTime=u.toDate(),t.renderEndTime=v},"checkTaskDates"),Wr=c(function(t,i,s,n,a){let h=!1,u=null;for(;t<=i;)h||(u=i.toDate()),h=de(t,s,n,a),h&&(i=i.add(1,"d")),t=t.add(1,"d");return[i,u]},"fixTaskDates"),Ot=c(function(t,i,s){if(s=s.trim(),c(v=>{const D=v.trim();return D==="x"||D==="X"},"isTimestampFormat")(i)&&/^\d+$/.test(s))return new Date(Number(s));const h=/^after\s+(?<ids>[\d\w- ]+)/.exec(s);if(h!==null){let v=null;for(const E of h.groups.ids.split(" ")){let g=at(E);g!==void 0&&(!v||g.endTime>v.endTime)&&(v=g)}if(v)return v.endTime;const D=new Date;return D.setHours(0,0,0,0),D}let u=X(s,i.trim(),!0);if(u.isValid())return u.toDate();{st.debug("Invalid date:"+s),st.debug("With date format:"+i.trim());const v=new Date(s);if(v===void 0||isNaN(v.getTime())||v.getFullYear()<-1e4||v.getFullYear()>1e4)throw new Error("Invalid date:"+s);return v}},"getStartDate"),he=c(function(t){const i=/^(\d+(?:\.\d+)?)([Mdhmswy]|ms)$/.exec(t.trim());return i!==null?[Number.parseFloat(i[1]),i[2]]:[NaN,"ms"]},"parseDuration"),me=c(function(t,i,s,n=!1){s=s.trim();const h=/^until\s+(?<ids>[\d\w- ]+)/.exec(s);if(h!==null){let g=null;for(const C of h.groups.ids.split(" ")){let w=at(C);w!==void 0&&(!g||w.startTime<g.startTime)&&(g=w)}if(g)return g.startTime;const L=new Date;return L.setHours(0,0,0,0),L}let u=X(s,i.trim(),!0);if(u.isValid())return n&&(u=u.add(1,"d")),u.toDate();let v=X(t);const[D,E]=he(s);if(!Number.isNaN(D)){const g=v.add(D,E);g.isValid()&&(v=g)}return v.toDate()},"getEndDate"),Dt=0,dt=c(function(t){return t===void 0?(Dt=Dt+1,"task"+Dt):t},"parseId"),Vr=c(function(t,i){let s;i.substr(0,1)===":"?s=i.substr(1,i.length):s=i;const n=s.split(","),a={};Xt(n,a,ue);for(let u=0;u<n.length;u++)n[u]=n[u].trim();let h="";switch(n.length){case 1:a.id=dt(),a.startTime=t.endTime,h=n[0];break;case 2:a.id=dt(),a.startTime=Ot(void 0,tt,n[0]),h=n[1];break;case 3:a.id=dt(n[0]),a.startTime=Ot(void 0,tt,n[1]),h=n[2];break}return h&&(a.endTime=me(a.startTime,tt,h,gt),a.manualEndTime=X(h,"YYYY-MM-DD",!0).isValid(),fe(a,tt,yt,kt)),a},"compileData"),zr=c(function(t,i){let s;i.substr(0,1)===":"?s=i.substr(1,i.length):s=i;const n=s.split(","),a={};Xt(n,a,ue);for(let h=0;h<n.length;h++)n[h]=n[h].trim();switch(n.length){case 1:a.id=dt(),a.startTime={type:"prevTaskEnd",id:t},a.endTime={data:n[0]};break;case 2:a.id=dt(),a.startTime={type:"getStartDate",startData:n[0]},a.endTime={data:n[1]};break;case 3:a.id=dt(n[0]),a.startTime={type:"getStartDate",startData:n[1]},a.endTime={data:n[2]};break}return a},"parseData"),Wt,Ct,B=[],ke={},Pr=c(function(t,i){const s={section:ft,type:ft,processed:!1,manualEndTime:!1,renderEndTime:null,raw:{data:i},task:t,classes:[]},n=zr(Ct,i);s.raw.startTime=n.startTime,s.raw.endTime=n.endTime,s.id=n.id,s.prevTaskId=Ct,s.active=n.active,s.done=n.done,s.crit=n.crit,s.milestone=n.milestone,s.vert=n.vert,s.order=Yt,Yt++;const a=B.push(s);Ct=s.id,ke[s.id]=a-1},"addTask"),at=c(function(t){const i=ke[t];return B[i]},"findTaskById"),Rr=c(function(t,i){const s={section:ft,type:ft,description:t,task:t,classes:[]},n=Vr(Wt,i);s.startTime=n.startTime,s.endTime=n.endTime,s.id=n.id,s.active=n.active,s.done=n.done,s.crit=n.crit,s.milestone=n.milestone,s.vert=n.vert,Wt=s,St.push(s)},"addTaskOrg"),oe=c(function(){const t=c(function(s){const n=B[s];let a="";switch(B[s].raw.startTime.type){case"prevTaskEnd":{const h=at(n.prevTaskId);n.startTime=h.endTime;break}case"getStartDate":a=Ot(void 0,tt,B[s].raw.startTime.startData),a&&(B[s].startTime=a);break}return B[s].startTime&&(B[s].endTime=me(B[s].startTime,tt,B[s].raw.endTime.data,gt),B[s].endTime&&(B[s].processed=!0,B[s].manualEndTime=X(B[s].raw.endTime.data,"YYYY-MM-DD",!0).isValid(),fe(B[s],tt,yt,kt))),B[s].processed},"compileTask");let i=!0;for(const[s,n]of B.entries())t(s),i=i&&n.processed;return i},"compileTasks"),Nr=c(function(t,i){let s=i;ut().securityLevel!=="loose"&&(s=Ce.sanitizeUrl(i)),t.split(",").forEach(function(n){at(n)!==void 0&&(ge(n,()=>{window.open(s,"_self")}),Nt.set(n,s))}),ye(t,"clickable")},"setLink"),ye=c(function(t,i){t.split(",").forEach(function(s){let n=at(s);n!==void 0&&n.classes.push(i)})},"setClass"),$r=c(function(t,i,s){if(ut().securityLevel!=="loose"||i===void 0)return;let n=[];if(typeof s=="string"){n=s.split(/,(?=(?:(?:[^"]*"){2})*[^"]*$)/);for(let h=0;h<n.length;h++){let u=n[h].trim();u.startsWith('"')&&u.endsWith('"')&&(u=u.substr(1,u.length-2)),n[h]=u}}n.length===0&&n.push(t),at(t)!==void 0&&ge(t,()=>{Ee.runFunc(i,...n)})},"setClickFun"),ge=c(function(t,i){Ht.push(function(){const s=lt?`${lt}-${t}`:t,n=document.querySelector(`[id="${s}"]`);n!==null&&n.addEventListener("click",function(){i()})},function(){const s=lt?`${lt}-${t}`:t,n=document.querySelector(`[id="${s}-text"]`);n!==null&&n.addEventListener("click",function(){i()})})},"pushFun"),Br=c(function(t,i,s){t.split(",").forEach(function(n){$r(n,i,s)}),ye(t,"clickable")},"setClickEvent"),Hr=c(function(t){Ht.forEach(function(i){i(t)})},"bindFunctions"),qr={getConfig:c(()=>ut().gantt,"getConfig"),clear:lr,setDateFormat:gr,getDateFormat:_r,enableInclusiveEndDates:pr,endDatesAreInclusive:vr,enableTopAxis:xr,topAxisEnabled:Tr,setAxisFormat:dr,getAxisFormat:fr,setTickInterval:hr,getTickInterval:mr,setTodayMarker:kr,getTodayMarker:yr,setAccTitle:we,getAccTitle:be,setDiagramTitle:Te,getDiagramTitle:xe,setDiagramId:ur,setDisplayMode:br,getDisplayMode:wr,setAccDescription:ve,getAccDescription:pe,addSection:Ir,getSections:Ar,getTasks:Fr,addTask:Pr,findTaskById:at,addTaskOrg:Rr,setIncludes:Dr,getIncludes:Cr,setExcludes:Sr,getExcludes:Er,setClickEvent:Br,setLink:Nr,getLinks:Mr,bindFunctions:Hr,parseDuration:he,isInvalidDate:de,setWeekday:Lr,getWeekday:Yr,setWeekend:Or};function Xt(t,i,s){let n=!0;for(;n;)n=!1,s.forEach(function(a){const h="^\\s*"+a+"\\s*$",u=new RegExp(h);t[0].match(u)&&(i[a]=!0,t.shift(1),n=!0)})}c(Xt,"getTaskTags");X.extend(Me);var Gr=c(function(){st.debug("Something is calling, setConf, remove the call")},"setConf"),ce={monday:Ne,tuesday:Re,wednesday:Pe,thursday:ze,friday:Ve,saturday:We,sunday:Oe},Xr=c((t,i)=>{let s=[...t].map(()=>-1/0),n=[...t].sort((h,u)=>h.startTime-u.startTime||h.order-u.order),a=0;for(const h of n)for(let u=0;u<s.length;u++)if(h.startTime>=s[u]){s[u]=h.endTime,h.order=u+i,u>a&&(a=u);break}return a},"getMaxIntersections"),et,At=1e4,Ur=c(function(t,i,s,n){const a=ut().gantt;n.db.setDiagramId(i);const h=ut().securityLevel;let u;h==="sandbox"&&(u=vt("#i"+i));const v=h==="sandbox"?vt(u.nodes()[0].contentDocument.body):vt("body"),D=h==="sandbox"?u.nodes()[0].contentDocument:document,E=D.getElementById(i);et=E.parentElement.offsetWidth,et===void 0&&(et=1200),a.useWidth!==void 0&&(et=a.useWidth);const g=n.db.getTasks();let L=[];for(const k of g)L.push(k.type);L=N(L);const C={};let w=2*a.topPadding;if(n.db.getDisplayMode()==="compact"||a.displayMode==="compact"){const k={};for(const b of g)k[b.section]===void 0?k[b.section]=[b]:k[b.section].push(b);let T=0;for(const b of Object.keys(k)){const y=Xr(k[b],T)+1;T+=y,w+=y*(a.barHeight+a.barGap),C[b]=y}}else{w+=g.length*(a.barHeight+a.barGap);for(const k of L)C[k]=g.filter(T=>T.type===k).length}E.setAttribute("viewBox","0 0 "+et+" "+w);const H=v.select(`[id="${i}"]`),I=Ie().domain([Ae(g,function(k){return k.startTime}),Fe(g,function(k){return k.endTime})]).rangeRound([0,et-a.leftPadding-a.rightPadding]);function _(k,T){const b=k.startTime,y=T.startTime;let m=0;return b>y?m=1:b<y&&(m=-1),m}c(_,"taskCompare"),g.sort(_),M(g,et,w),_e(H,w,et,a.useMaxWidth),H.append("text").text(n.db.getDiagramTitle()).attr("x",et/2).attr("y",a.titleTopMargin).attr("class","titleText");function M(k,T,b){const y=a.barHeight,m=y+a.barGap,o=a.topPadding,l=a.leftPadding,d=Le().domain([0,L.length]).range(["#00B9FA","#F95002"]).interpolate(Ye);W(m,o,l,T,b,k,n.db.getExcludes(),n.db.getIncludes()),R(l,o,T,b),O(k,m,o,l,y,d,T),q(m,o),z(l,o,T,b)}c(M,"makeGantt");function O(k,T,b,y,m,o,l){k.sort((e,p)=>e.vert===p.vert?0:e.vert?1:-1);const f=[...new Set(k.map(e=>e.order))].map(e=>k.find(p=>p.order===e));H.append("g").selectAll("rect").data(f).enter().append("rect").attr("x",0).attr("y",function(e,p){return p=e.order,p*T+b-2}).attr("width",function(){return l-a.rightPadding/2}).attr("height",T).attr("class",function(e){for(const[p,Y]of L.entries())if(e.type===Y)return"section section"+p%a.numberSectionStyles;return"section section0"}).enter();const x=H.append("g").selectAll("rect").data(k).enter(),r=n.db.getLinks();if(x.append("rect").attr("id",function(e){return i+"-"+e.id}).attr("rx",3).attr("ry",3).attr("x",function(e){return e.milestone?I(e.startTime)+y+.5*(I(e.endTime)-I(e.startTime))-.5*m:I(e.startTime)+y}).attr("y",function(e,p){return p=e.order,e.vert?a.gridLineStartPadding:p*T+b}).attr("width",function(e){return e.milestone?m:e.vert?.08*m:I(e.renderEndTime||e.endTime)-I(e.startTime)}).attr("height",function(e){return e.vert?g.length*(a.barHeight+a.barGap)+a.barHeight*2:m}).attr("transform-origin",function(e,p){return p=e.order,(I(e.startTime)+y+.5*(I(e.endTime)-I(e.startTime))).toString()+"px "+(p*T+b+.5*m).toString()+"px"}).attr("class",function(e){const p="task";let Y="";e.classes.length>0&&(Y=e.classes.join(" "));let F=0;for(const[G,S]of L.entries())e.type===S&&(F=G%a.numberSectionStyles);let A="";return e.active?e.crit?A+=" activeCrit":A=" active":e.done?e.crit?A=" doneCrit":A=" done":e.crit&&(A+=" crit"),A.length===0&&(A=" task"),e.milestone&&(A=" milestone "+A),e.vert&&(A=" vert "+A),A+=F,A+=" "+Y,p+A}),x.append("text").attr("id",function(e){return i+"-"+e.id+"-text"}).text(function(e){return e.task}).attr("font-size",a.fontSize).attr("x",function(e){let p=I(e.startTime),Y=I(e.renderEndTime||e.endTime);if(e.milestone&&(p+=.5*(I(e.endTime)-I(e.startTime))-.5*m,Y=p+m),e.vert)return I(e.startTime)+y;const F=this.getBBox().width;return F>Y-p?Y+F+1.5*a.leftPadding>l?p+y-5:Y+y+5:(Y-p)/2+p+y}).attr("y",function(e,p){return e.vert?a.gridLineStartPadding+g.length*(a.barHeight+a.barGap)+60:(p=e.order,p*T+a.barHeight/2+(a.fontSize/2-2)+b)}).attr("text-height",m).attr("class",function(e){const p=I(e.startTime);let Y=I(e.endTime);e.milestone&&(Y=p+m);const F=this.getBBox().width;let A="";e.classes.length>0&&(A=e.classes.join(" "));let G=0;for(const[Q,rt]of L.entries())e.type===rt&&(G=Q%a.numberSectionStyles);let S="";return e.active&&(e.crit?S="activeCritText"+G:S="activeText"+G),e.done?e.crit?S=S+" doneCritText"+G:S=S+" doneText"+G:e.crit&&(S=S+" critText"+G),e.milestone&&(S+=" milestoneText"),e.vert&&(S+=" vertText"),F>Y-p?Y+F+1.5*a.leftPadding>l?A+" taskTextOutsideLeft taskTextOutside"+G+" "+S:A+" taskTextOutsideRight taskTextOutside"+G+" "+S+" width-"+F:A+" taskText taskText"+G+" "+S+" width-"+F}),ut().securityLevel==="sandbox"){let e;e=vt("#i"+i);const p=e.nodes()[0].contentDocument;x.filter(function(Y){return r.has(Y.id)}).each(function(Y){var F=p.querySelector("#"+CSS.escape(i+"-"+Y.id)),A=p.querySelector("#"+CSS.escape(i+"-"+Y.id+"-text"));const G=F.parentNode;var S=p.createElement("a");S.setAttribute("xlink:href",r.get(Y.id)),S.setAttribute("target","_top"),G.appendChild(S),S.appendChild(F),S.appendChild(A)})}}c(O,"drawRects");function W(k,T,b,y,m,o,l,d){if(l.length===0&&d.length===0)return;let f,x;for(const{startTime:F,endTime:A}of o)(f===void 0||F<f)&&(f=F),(x===void 0||A>x)&&(x=A);if(!f||!x)return;if(X(x).diff(X(f),"year")>5){st.warn("The difference between the min and max time is more than 5 years. This will cause performance issues. Skipping drawing exclude days.");return}const r=n.db.getDateFormat(),V=[];let e=null,p=X(f);for(;p.valueOf()<=x;)n.db.isInvalidDate(p,r,l,d)?e?e.end=p:e={start:p,end:p}:e&&(V.push(e),e=null),p=p.add(1,"d");H.append("g").selectAll("rect").data(V).enter().append("rect").attr("id",F=>i+"-exclude-"+F.start.format("YYYY-MM-DD")).attr("x",F=>I(F.start.startOf("day"))+b).attr("y",a.gridLineStartPadding).attr("width",F=>I(F.end.endOf("day"))-I(F.start.startOf("day"))).attr("height",m-T-a.gridLineStartPadding).attr("transform-origin",function(F,A){return(I(F.start)+b+.5*(I(F.end)-I(F.start))).toString()+"px "+(A*k+.5*m).toString()+"px"}).attr("class","exclude-range")}c(W,"drawExcludeDays");function P(k,T,b,y){if(b<=0||k>T)return 1/0;const m=T-k,o=X.duration({[y??"day"]:b}).asMilliseconds();return o<=0?1/0:Math.ceil(m/o)}c(P,"getEstimatedTickCount");function R(k,T,b,y){const m=n.db.getDateFormat(),o=n.db.getAxisFormat();let l;o?l=o:m==="D"?l="%d":l=a.axisFormat??"%Y-%m-%d";let d=je(I).tickSize(-y+T+a.gridLineStartPadding).tickFormat(jt(l));const x=/^([1-9]\d*)(millisecond|second|minute|hour|day|week|month)$/.exec(n.db.getTickInterval()||a.tickInterval);if(x!==null){const r=parseInt(x[1],10);if(isNaN(r)||r<=0)st.warn(`Invalid tick interval value: "${x[1]}". Skipping custom tick interval.`);else{const V=x[2],e=n.db.getWeekday()||a.weekday,p=I.domain(),Y=p[0],F=p[1],A=P(Y,F,r,V);if(A>At)st.warn(`The tick interval "${r}${V}" would generate ${A} ticks, which exceeds the maximum allowed (${At}). This may indicate an invalid date or time range. Skipping custom tick interval.`);else switch(V){case"millisecond":d.ticks(ee.every(r));break;case"second":d.ticks(te.every(r));break;case"minute":d.ticks(Jt.every(r));break;case"hour":d.ticks(Kt.every(r));break;case"day":d.ticks(Qt.every(r));break;case"week":d.ticks(ce[e].every(r));break;case"month":d.ticks(Zt.every(r));break}}}if(H.append("g").attr("class","grid").attr("transform","translate("+k+", "+(y-50)+")").call(d).selectAll("text").style("text-anchor","middle").attr("fill","#000").attr("stroke","none").attr("font-size",10).attr("dy","1em"),n.db.topAxisEnabled()||a.topAxis){let r=Ue(I).tickSize(-y+T+a.gridLineStartPadding).tickFormat(jt(l));if(x!==null){const V=parseInt(x[1],10);if(isNaN(V)||V<=0)st.warn(`Invalid tick interval value: "${x[1]}". Skipping custom tick interval.`);else{const e=x[2],p=n.db.getWeekday()||a.weekday,Y=I.domain(),F=Y[0],A=Y[1];if(P(F,A,V,e)<=At)switch(e){case"millisecond":r.ticks(ee.every(V));break;case"second":r.ticks(te.every(V));break;case"minute":r.ticks(Jt.every(V));break;case"hour":r.ticks(Kt.every(V));break;case"day":r.ticks(Qt.every(V));break;case"week":r.ticks(ce[p].every(V));break;case"month":r.ticks(Zt.every(V));break}}}H.append("g").attr("class","grid").attr("transform","translate("+k+", "+T+")").call(r).selectAll("text").style("text-anchor","middle").attr("fill","#000").attr("stroke","none").attr("font-size",10)}}c(R,"makeGrid");function q(k,T){let b=0;const y=Object.keys(C).map(m=>[m,C[m]]);H.append("g").selectAll("text").data(y).enter().append(function(m){const o=m[0].split(De.lineBreakRegex),l=-(o.length-1)/2,d=D.createElementNS("http://www.w3.org/2000/svg","text");d.setAttribute("dy",l+"em");for(const[f,x]of o.entries()){const r=D.createElementNS("http://www.w3.org/2000/svg","tspan");r.setAttribute("alignment-baseline","central"),r.setAttribute("x","10"),f>0&&r.setAttribute("dy","1em"),r.textContent=x,d.appendChild(r)}return d}).attr("x",10).attr("y",function(m,o){if(o>0)for(let l=0;l<o;l++)return b+=y[o-1][1],m[1]*k/2+b*k+T;else return m[1]*k/2+T}).attr("font-size",a.sectionFontSize).attr("class",function(m){for(const[o,l]of L.entries())if(m[0]===l)return"sectionTitle sectionTitle"+o%a.numberSectionStyles;return"sectionTitle"})}c(q,"vertLabels");function z(k,T,b,y){const m=n.db.getTodayMarker();if(m==="off")return;const o=H.append("g").attr("class","today"),l=new Date,d=o.append("line");d.attr("x1",I(l)+k).attr("x2",I(l)+k).attr("y1",a.titleTopMargin).attr("y2",y-a.titleTopMargin).attr("class","today"),m!==""&&d.attr("style",m.replace(/,/g,";"))}c(z,"drawToday");function N(k){const T={},b=[];for(let y=0,m=k.length;y<m;++y)Object.prototype.hasOwnProperty.call(T,k[y])||(T[k[y]]=!0,b.push(k[y]));return b}c(N,"checkUnique")},"draw"),jr={setConf:Gr,draw:Ur},Zr=c(t=>`
  .mermaid-main-font {
        font-family: ${t.fontFamily};
  }

  .exclude-range {
    fill: ${t.excludeBkgColor};
  }

  .section {
    stroke: none;
    opacity: 0.2;
  }

  .section0 {
    fill: ${t.sectionBkgColor};
  }

  .section2 {
    fill: ${t.sectionBkgColor2};
  }

  .section1,
  .section3 {
    fill: ${t.altSectionBkgColor};
    opacity: 0.2;
  }

  .sectionTitle0 {
    fill: ${t.titleColor};
  }

  .sectionTitle1 {
    fill: ${t.titleColor};
  }

  .sectionTitle2 {
    fill: ${t.titleColor};
  }

  .sectionTitle3 {
    fill: ${t.titleColor};
  }

  .sectionTitle {
    text-anchor: start;
    font-family: ${t.fontFamily};
  }


  /* Grid and axis */

  .grid .tick {
    stroke: ${t.gridColor};
    opacity: 0.8;
    shape-rendering: crispEdges;
  }

  .grid .tick text {
    font-family: ${t.fontFamily};
    fill: ${t.textColor};
  }

  .grid path {
    stroke-width: 0;
  }


  /* Today line */

  .today {
    fill: none;
    stroke: ${t.todayLineColor};
    stroke-width: 2px;
  }


  /* Task styling */

  /* Default task */

  .task {
    stroke-width: 2;
  }

  .taskText {
    text-anchor: middle;
    font-family: ${t.fontFamily};
  }

  .taskTextOutsideRight {
    fill: ${t.taskTextDarkColor};
    text-anchor: start;
    font-family: ${t.fontFamily};
  }

  .taskTextOutsideLeft {
    fill: ${t.taskTextDarkColor};
    text-anchor: end;
  }


  /* Special case clickable */

  .task.clickable {
    cursor: pointer;
  }

  .taskText.clickable {
    cursor: pointer;
    fill: ${t.taskTextClickableColor} !important;
    font-weight: bold;
  }

  .taskTextOutsideLeft.clickable {
    cursor: pointer;
    fill: ${t.taskTextClickableColor} !important;
    font-weight: bold;
  }

  .taskTextOutsideRight.clickable {
    cursor: pointer;
    fill: ${t.taskTextClickableColor} !important;
    font-weight: bold;
  }


  /* Specific task settings for the sections*/

  .taskText0,
  .taskText1,
  .taskText2,
  .taskText3 {
    fill: ${t.taskTextColor};
  }

  .task0,
  .task1,
  .task2,
  .task3 {
    fill: ${t.taskBkgColor};
    stroke: ${t.taskBorderColor};
  }

  .taskTextOutside0,
  .taskTextOutside2
  {
    fill: ${t.taskTextOutsideColor};
  }

  .taskTextOutside1,
  .taskTextOutside3 {
    fill: ${t.taskTextOutsideColor};
  }


  /* Active task */

  .active0,
  .active1,
  .active2,
  .active3 {
    fill: ${t.activeTaskBkgColor};
    stroke: ${t.activeTaskBorderColor};
  }

  .activeText0,
  .activeText1,
  .activeText2,
  .activeText3 {
    fill: ${t.taskTextDarkColor} !important;
  }


  /* Completed task */

  .done0,
  .done1,
  .done2,
  .done3 {
    stroke: ${t.doneTaskBorderColor};
    fill: ${t.doneTaskBkgColor};
    stroke-width: 2;
  }

  .doneText0,
  .doneText1,
  .doneText2,
  .doneText3 {
    fill: ${t.taskTextDarkColor} !important;
  }

  /* Done task text displayed outside the bar sits against the diagram background,
     not against the done-task bar, so it must use the outside/contrast color. */
  .doneText0.taskTextOutsideLeft,
  .doneText0.taskTextOutsideRight,
  .doneText1.taskTextOutsideLeft,
  .doneText1.taskTextOutsideRight,
  .doneText2.taskTextOutsideLeft,
  .doneText2.taskTextOutsideRight,
  .doneText3.taskTextOutsideLeft,
  .doneText3.taskTextOutsideRight {
    fill: ${t.taskTextOutsideColor} !important;
  }


  /* Tasks on the critical line */

  .crit0,
  .crit1,
  .crit2,
  .crit3 {
    stroke: ${t.critBorderColor};
    fill: ${t.critBkgColor};
    stroke-width: 2;
  }

  .activeCrit0,
  .activeCrit1,
  .activeCrit2,
  .activeCrit3 {
    stroke: ${t.critBorderColor};
    fill: ${t.activeTaskBkgColor};
    stroke-width: 2;
  }

  .doneCrit0,
  .doneCrit1,
  .doneCrit2,
  .doneCrit3 {
    stroke: ${t.critBorderColor};
    fill: ${t.doneTaskBkgColor};
    stroke-width: 2;
    cursor: pointer;
    shape-rendering: crispEdges;
  }

  .milestone {
    transform: rotate(45deg) scale(0.8,0.8);
  }

  .milestoneText {
    font-style: italic;
  }
  .doneCritText0,
  .doneCritText1,
  .doneCritText2,
  .doneCritText3 {
    fill: ${t.taskTextDarkColor} !important;
  }

  /* Done-crit task text outside the bar — same reasoning as doneText above. */
  .doneCritText0.taskTextOutsideLeft,
  .doneCritText0.taskTextOutsideRight,
  .doneCritText1.taskTextOutsideLeft,
  .doneCritText1.taskTextOutsideRight,
  .doneCritText2.taskTextOutsideLeft,
  .doneCritText2.taskTextOutsideRight,
  .doneCritText3.taskTextOutsideLeft,
  .doneCritText3.taskTextOutsideRight {
    fill: ${t.taskTextOutsideColor} !important;
  }

  .vert {
    stroke: ${t.vertLineColor};
  }

  .vertText {
    font-size: 15px;
    text-anchor: middle;
    fill: ${t.vertLineColor} !important;
  }

  .activeCritText0,
  .activeCritText1,
  .activeCritText2,
  .activeCritText3 {
    fill: ${t.taskTextDarkColor} !important;
  }

  .titleText {
    text-anchor: middle;
    font-size: 18px;
    fill: ${t.titleColor||t.textColor};
    font-family: ${t.fontFamily};
  }
`,"getStyles"),Qr=Zr,ci={parser:cr,db:qr,renderer:jr,styles:Qr};export{ci as diagram};
