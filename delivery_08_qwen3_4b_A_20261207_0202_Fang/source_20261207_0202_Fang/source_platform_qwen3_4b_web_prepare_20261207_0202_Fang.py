from pathlib import Path
import argparse
import hashlib
import json
import shutil
import tarfile


def sha(data):
    return hashlib.sha256(data).hexdigest()


def replace_once(text, old, new):
    if text.count(old)!=1:
        raise ValueError("D11 text console source has changed")
    return text.replace(old,new)


def question_cards(path):
    raw = path.read_bytes()
    if sha(raw) != "cb919391c3eb1bad538514df3a1feb957292288c8a6118185e3cb67848f0bff4":
        raise ValueError("revised Chen rubric differs from the frozen evaluation manifest")
    cards = {"F0413_C01": [], "F0417_C01": []}
    for item in json.loads(raw.decode("utf-8-sig"))["chen_original"]:
        turns = [dict(turn=t["turn"], question=t["question"]) for t in item["turns"]]
        cards[item["case"]].append(dict(id=item["question_id"], category=item["category"], turns=turns))
    return cards


def prepare(source, node, dest, rubric=None):
    here=Path(__file__).resolve().parent
    pins=json.loads((here/'upstream-sha256.json').read_text(encoding='utf-8'))
    questions=question_cards(rubric or source.parent/'chen_retest_20261205/manifest.json')
    dest.mkdir(parents=True,exist_ok=False)
    for rel,expected in pins.items():
        data=(source/rel).read_bytes()
        if sha(data)!=expected:
            raise ValueError(f"D11 source changed: {rel}")
        target=dest/rel
        target.parent.mkdir(exist_ok=True)
        if target.name.startswith('cases_'):
            cases=[c for c in json.loads(data.decode('utf-8-sig')) if c['id'] in ('F0413_C01','F0417_C01')]
            if {c['id'] for c in cases}!={'F0413_C01','F0417_C01'} or len(cases)!=2:
                raise ValueError('expected both locked cases')
            for card in cases:
                card["question_cards"]=questions[card["id"]]
                card["questions"]=[t["question"] for q in card["question_cards"] for t in q["turns"]]
            data=json.dumps(cases,ensure_ascii=False).encode()
        elif target.name.startswith('serve_'):
            server="import {replyTextTurn} from './generate_text.mjs';\n"+data.decode('utf-8-sig')
            server=replace_once(server,"questions:c.questions,identity:c.identity",
                                "questions:c.questions,question_cards:c.question_cards,identity:c.identity")
            server=replace_once(server,"reply(200,await station.ask({...data,mode:'text',output:'text'}))",
                                "await replyTextTurn(res,()=>station.ask({...data,mode:'text',output:'text'}))")
            data=server.encode()
        elif target.name.startswith('text_console_'):
            page=data.decode('utf-8-sig')
            page=replace_once(page,'Jetson 本地运行','Qwen3-4B · 本地推理')
            page=replace_once(page,'<button id="downloadTxt"', '<a href="/history" target="_blank" rel="noopener">已保存的会话</a><button id="downloadTxt"')
            page=replace_once(page,"+' 秒 · 已保存'", "+' 秒 · 实时生成 · 答案缓存已绕过'")
            page=replace_once(page,"if(!r.ok)throw Error(packet.error", "if(!r.ok||packet.error)throw Error(packet.error")
            page=replace_once(page,'<h2>参考问句</h2><p class="hint">点击填入，也可以用自己的说法。</p><div id="questions" class="questions"></div>',
                              '<h2><label for="questions">题卡问句</label></h2><p class="hint">选择问句填入，也可以自行输入。</p><select id="questions"></select>')
            start=page.index("function preview()")
            end=page.index("\n",start)
            page=replace_once(page,page[start:end],(here/"question_picker.js").read_text(encoding="utf8").rstrip())
            data=page.encode()
        target.write_bytes(data)
    app=dest/'d11_20261126_0235_Fang'
    for module in ('generate_text.mjs','text_gateway.mjs'):
        shutil.copyfile(here/module,app/module)
    pinned='6e51a2ada00f0011cc266f65d98922b403d7ad88f809ca2aa615a5fe1ce6e86c'
    with node.open('rb') as stream:
        if hashlib.file_digest(stream,'sha256').hexdigest()!=pinned:
            raise ValueError('D11 ARM64 Node archive differs')
    runtime=dest/'runtime'
    runtime.mkdir()
    with tarfile.open(node,'r:xz') as archive:
        for member,name in [('bin/node','node'),('LICENSE','LICENSE')]:
            entry=archive.getmember('node-v24.22.3-linux-arm64/'+member)
            if not entry.isfile():
                raise ValueError(f'unexpected Node archive member type: {member}')
            with archive.extractfile(entry) as src, (runtime/name).open('xb') as target:
                shutil.copyfileobj(src,target)
    (runtime/'node').chmod(0o755)
    manifest={p.relative_to(dest).as_posix():sha(p.read_bytes()) for p in sorted(dest.rglob('*')) if p.is_file()}
    (dest/'manifest.json').write_text(json.dumps(manifest,indent=2)+'\n',encoding='utf-8')


def package(source, destination):
    manifest=json.loads((source/"manifest.json").read_bytes())
    with tarfile.open(destination,"x:gz",compresslevel=4) as archive:
        for name in sorted([*manifest,"manifest.json"]):
            path=source/name
            entry=archive.gettarinfo(str(path),arcname=name)
            entry.mode=0o755 if name=="runtime/node" else 0o644
            entry.uid=entry.gid=0
            entry.uname=entry.gname=""
            entry.mtime=0
            with path.open("rb") as stream:
                archive.addfile(entry,stream)
    with tarfile.open(destination) as archive:
        if json.load(archive.extractfile("manifest.json"))!=manifest or archive.getmember("runtime/node").mode!=0o755:
            raise ValueError("invalid packaged runtime or manifest")
        for name,value in manifest.items():
            with archive.extractfile(name) as stream:
                if hashlib.file_digest(stream,"sha256").hexdigest()!=value:
                    raise ValueError("packaged file differs: "+name)


if __name__=='__main__':
    p=argparse.ArgumentParser(description='Build the offline KV260 text gateway from the original D11 text package.')
    for name in ('source','node_archive','destination'):
        p.add_argument(name,type=Path)
    p.add_argument("--rubric", type=Path, help="frozen chen_retest_20261205 manifest")
    p.add_argument("--archive", type=Path, help="write and verify the offline ARM64 gateway archive")
    a=p.parse_args()
    prepare(a.source,a.node_archive,a.destination,a.rubric)
    if a.archive:
        package(a.destination,a.archive)
