function preview(){
  const card=selected();
  $('identity').textContent=card?.identity||'';
  const picker=$('questions');
  picker.replaceChildren(new Option('选择问句',''));
  let group=null;
  for(const item of card?.question_cards??[]){
    const label=item.turns.length>1?'多轮 · '+item.turns[0].question:
      (item.category==='background'?'背景问句':'单轮问句');
    if(!group||group.label!==label){
      group=document.createElement('optgroup');
      group.label=label;
      picker.append(group);
    }
    for(const turn of item.turns){
      const prefix=item.turns.length===1?'':(turn.turn===1?'首问 · ':'追问 '+(turn.turn-1)+' · ');
      const option=new Option(prefix+turn.question,turn.question);
      option.dataset.questionId=item.id;
      option.dataset.turn=String(turn.turn);
      group.append(option);
    }
  }
  picker.onchange=()=>{
    if(picker.selectedIndex>0){
      $('question').value=picker.value;
      $('question').focus();
      picker.selectedIndex=0;
    }
  };
}
