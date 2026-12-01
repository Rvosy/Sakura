"""Windows/browser settings journey with real plugins and isolated configuration.

Native window transport is replaced; plugin load/save/actions and model HTTP probes
run through the production Core boundary. Never touches the user's live settings.
"""
import functools
import http.server
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from playwright.sync_api import expect, sync_playwright
from app.core_host.plugin_application import PluginApplicationHost
from app.core_host.plugin_settings import PluginSettingsBoundary
from app.core_host.provider_settings import ProviderSettingsBoundary
from app.config.model_references import ModelReferenceRepository, OPENAI_SERVICE
from app.plugin_sdk.sakura_tools import ToolRegistry
from app.storage.runtime_roots import RuntimeRoots, DistributionPaths

SCRIPT = r"""
import { createPluginSettingsFeature } from './plugin-settings.js';
import { createProviderSettingsFeature } from './provider-settings.js';
import { createErrorDialog } from '../core/error-dialog.js';
import { enhanceSelect, refreshSelect, closeSelects, focusSelect } from './select-control.js';
let feature, models;
const errorDialog = createErrorDialog({ document });
function showPage(id) {
  document.querySelectorAll('.settings-page').forEach(p=>{p.classList.toggle('is-active',p.id==='page-'+id);p.hidden=p.id!=='page-'+id;});
  document.querySelectorAll('.nav-item').forEach(b=>b.classList.toggle('is-active',b.dataset.page===id));
  document.getElementById('pageTitle').textContent = document.querySelector(`[data-page="${id}"] .nav-item-label`)?.textContent || id;
  document.querySelector('.page-scroll').classList.toggle('is-admin-active', ['providers','memory','plugins'].includes(id));
  feature?.onPageChanged(id);
  models?.onPageChanged(id);
}
function dirty(){document.getElementById('applyButton').disabled=!(feature?.isDirty()||models?.isDirty());}
feature=createPluginSettingsFeature({document,window,invoke:window.nativeInvoke,onDirty:dirty,onError:(error,message)=>{window.lastError=message;if(error)errorDialog.show({error,message});else errorDialog.close();},notify:()=>{},confirmAction:async()=>true,enhanceSelect,refreshSelect,closeSelects,focusSelect,replayMotion:()=>{},removeOverlayAfterExit:async e=>e.remove(),showPage,isCharacterTransitioning:()=>false,hasPendingCharacterSelection:()=>false,getModelSlots:()=>models?.getModelSlots() || [],onModelCatalogChanged:()=>models?.refreshChoices()});
models=createProviderSettingsFeature({document,invoke:window.nativeInvoke,onDirty:dirty,onError:e=>{throw e;},enhanceSelect,focusSelect,showPage,getProviderCatalog:()=>feature.providerCatalog()});
feature.initialize(await window.nativeInvoke('settings_plugins_get')); await models.initialize();
window.feature=feature; window.models=models; window.showPage=showPage;
document.querySelectorAll('.nav-item').forEach(b=>b.onclick=()=>showPage(b.dataset.page));
document.getElementById('applyButton').onclick=async()=>{const surfaces=document.querySelectorAll('[data-submission-lock]');surfaces.forEach(e=>e.inert=true);try {if(models.isDirty())models.validate();await feature.save();await models.refreshCurrent({preserveDraft:true});if(models.isDirty())await models.save();dirty();}catch(e){if(!models.handleValidationError(e))window.lastError=String(e);}finally{surfaces.forEach(e=>e.inert=false);}};
showPage('providers');document.body.dataset.ready='true';
"""


def check_provider_dialog(page, title):
    dialog = page.get_by_role('dialog', name=title, exact=True)
    expect(dialog).to_be_visible()
    # Compare the dialog's controls with a normal settings button in the same viewport.
    box = dialog.evaluate("""el => {
      const rect = el.getBoundingClientRect();
      const controls = [...el.querySelectorAll('button')].map(button => button.getBoundingClientRect().height);
      return {height: rect.height, viewport: innerHeight, top: rect.top, bottom: innerHeight - rect.bottom,
        largest: Math.max(...controls), normal: document.getElementById('applyButton').getBoundingClientRect().height};
    }""")
    assert box['height'] < box['viewport'] * 0.8 and box['largest'] < box['normal'] * 1.7, (title, box)
    assert abs(box['top'] - box['bottom']) < 3, (title, box)
    return dialog


def check_provider_window(page, origin, output, invoke):
    """Exercise the normal settings entry point with only native IPC replaced."""
    page.expose_function("nativeInvoke", invoke)
    page.add_init_script("""window.__TAURI__ = {
      core: {invoke: async (command, args) => {
        if (/^settings_(plugins|provider_model)_/.test(command)) return nativeInvoke(command, args);
        if (command === 'settings_capability_manifest') return {
          schemaVersion:1, windowGeneration:1, unavailableReasons:{},
          sections:Object.fromEntries([['providers','providers.manage'],['model','model.chat_slot'],['plugins','plugins.manage']]
            .map(([id, feature])=>[id,{status:'available',features:{[feature]:'available'}}]))
        };
        if (command === 'settings_asr_get') return {providers:[]};
        if (command === 'settings_voice_cache_get') return {directory:'',maxMegabytes:64,idleFill:false};
        return {};
      }},
      event:{listen:async()=>()=>{}},
      window:{getCurrentWindow:()=>({onCloseRequested:async()=>()=>{},onResized:async()=>()=>{},
        setDecorations:async()=>{},isMaximized:async()=>false})}
    };""")
    page.goto(origin + '/desktop/frontend/settings/')
    page.locator('[data-page="providers"]').click()
    add = page.get_by_role('button', name='添加模型服务', exact=True)
    toasts = page.locator('#toastStack')
    header = page.locator('.provider-detail-head')
    key = page.get_by_label('API Key', exact=True)
    expect(key).to_have_value('')
    expect(page.locator('.provider-model-note')).to_have_text('对话模型')
    key.fill('temporary-key')
    page.get_by_role('button', name='显示 API Key').click()
    expect(key).to_have_attribute('type', 'text')
    page.get_by_role('button', name='隐藏 API Key').click()
    expect(key).to_have_attribute('type', 'password')
    page.locator('#cancelButton').click()
    page.get_by_role('button', name='继续编辑').click()
    expect(key).to_have_value('temporary-key')
    add.click()
    check_provider_dialog(page, '添加模型服务')
    page.get_by_role('button', name='DeepSeek', exact=True).click()
    expect(page.get_by_label('API 地址')).to_have_value('https://api.deepseek.com/v1')
    search = page.get_by_role('searchbox', name='搜索模型服务')
    search.fill('DeepSeek')
    expect(page.locator('.provider-card')).to_have_count(1)
    page.get_by_role('button', name='清空搜索').click()
    page.get_by_role('button', name='删除模型服务').click()
    page.locator('.confirm-dialog').get_by_role('button', name='确认', exact=True).click()
    expect(key).to_have_value('temporary-key')

    add.click()
    page.get_by_role('button', name='OpenAI Official', exact=True).click()
    expect(page.get_by_role('button', name='登录 ChatGPT', exact=True)).to_be_visible()
    page.screenshot(path=str(output/'provider-codex.png'))
    page.get_by_role('button', name='删除模型服务').click()
    page.locator('.confirm-dialog').get_by_role('button', name='确认', exact=True).click()
    expect(key).to_have_value('temporary-key')

    manual = page.get_by_placeholder('手动添加模型 ID')
    for model in ['slow-test', 'alpha', 'beta', 'gamma', 'delta']:
        manual.fill(model)
        manual.press('Enter')
    page.get_by_role('button', name='筛选模型', exact=True).click()
    page.get_by_role('searchbox', name='筛选当前服务的模型').fill('slow')
    expect(page.locator('.provider-model-row:visible')).to_have_count(1)
    page.get_by_role('button', name='测试 slow-test', exact=True).click()
    expect(toasts).to_be_empty()
    expect(page.get_by_text(re.compile('正在测试|测试中'))).to_have_count(0)
    expect(page.locator('.provider-wavy-active[d]:not([d=""])').first).to_be_visible()
    page.get_by_role('button', name='取消测试 slow-test').click()
    page.get_by_role('button', name='筛选模型', exact=True).click()
    expect(toasts).to_be_empty()
    page.get_by_role('button', name='测试连接', exact=True).click()
    success = toasts.get_by_text('测试成功', exact=True)
    expect(success).to_be_visible()
    expect(header).not_to_contain_text('测试成功')
    expect(page.get_by_role('button', name='fixture-model 测试通过，点击重测')).to_be_visible()
    expect(page.locator('.provider-probe-track')).to_have_count(0)
    expect(page.get_by_role('button', name='测试 slow-test', exact=True)).to_be_enabled()
    page.set_viewport_size({'width': 1200, 'height': 800})
    page.screenshot(path=str(output/'provider-1200-light.png'))
    page.set_viewport_size({'width': 900, 'height': 720})
    page.evaluate("""async () => {
      const {applyRuntimeThemeTokens} = await import('../core/theme-runtime.js');
      applyRuntimeThemeTokens({primary:'#94d6bb',primaryHover:'#b7e9cc',accent:'#ee9ab7',text:'#e2ecf5',
        secondaryText:'#a9bcd1',mutedText:'#8196ae',pageBackground:'#1c2532',panelBackground:'#243142',
        inputBackground:'#18212c',bubbleBackground:'#2c3c50',border:'#465c73'});
    }""")
    expect(page.locator('.provider-card.is-selected')).to_have_css('border-top-color', 'rgb(148, 214, 187)')
    expect(page.locator('#saveButton')).to_be_in_viewport(ratio=1)
    expect(page.get_by_role('button', name='删除模型服务')).to_be_in_viewport(ratio=1)
    assert page.locator('.provider-detail').evaluate('el => el.scrollWidth <= el.clientWidth')
    page.screenshot(path=str(output/'provider-900-dark.png'))
    add.click()
    check_provider_dialog(page, '添加模型服务')
    page.screenshot(path=str(output/'provider-presets-dark.png'), animations='disabled')
    page.keyboard.press('Escape')
    page.get_by_role('button', name='获取模型列表', exact=True).click()
    picker = check_provider_dialog(page, '获取到 3 个模型')
    for control in [picker.get_by_role('searchbox'), search]:
        expect(control).to_have_css('background-color', 'rgb(24, 33, 44)')
        expect(control).to_have_css('color', 'rgb(226, 236, 245)')
        expect(control).to_have_css('appearance', 'none')
    page.screenshot(path=str(output/'provider-model-picker-dark.png'), animations='disabled')
    page.keyboard.press('Escape')

    page.get_by_role('button', name='筛选模型', exact=True).click()
    expect(page.get_by_role('searchbox', name='筛选当前服务的模型')).to_have_css('background-color', 'rgb(24, 33, 44)')
    expect(success).to_be_hidden()
    page.get_by_role('button', name='测试 alpha', exact=True).click()
    failure = toasts.get_by_text('测试失败 429', exact=True)
    expect(header).not_to_contain_text('测试失败')
    expect(failure).to_be_in_viewport(ratio=1)
    page.screenshot(path=str(output/'provider-test-failed-dark.png'), animations='disabled')
    details = page.locator('.sakura-error-dialog')
    expect(details).to_be_hidden()
    page.get_by_role('button', name='alpha 测试失败，点击查看详情').click()
    details.locator('summary').click()
    expect(details.locator('pre')).to_contain_text('fixture rate limit')
    details.get_by_role('button', name='关闭', exact=True).click()
    key.fill('another-key')
    expect(page.get_by_role('button', name='测试 alpha', exact=True)).to_be_visible()
    key.fill('temporary-key')
    page.locator('[data-page="model"]').click()
    page.locator('[data-page="providers"]').click()
    expect(key).to_have_value('temporary-key')
    page.get_by_role('button', name='清空模型', exact=True).click()
    page.get_by_role('dialog').get_by_role('button', name='取消', exact=True).click()
    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(page.locator('.provider-model-row')).to_have_count(6)
    page.get_by_role('button', name='清空模型', exact=True).click()
    page.get_by_role('dialog').get_by_role('button', name='确认', exact=True).click()
    expect(page.locator('.provider-model-row')).to_have_count(0)
    expect(page.get_by_role('button', name='1 项模型引用失效')).to_be_visible()
    expect(page.locator('.sakura-error-dialog')).to_be_hidden()
    page.close()


def run():
    requests = []
    release_test = threading.Event()
    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if payload['model'] == 'alpha':
                self.send_response(429)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"fixture rate limit"}}')
                return
            if payload['model'] == 'slow-test':
                release_test.wait(8)
            body = json.dumps({'choices':[{'message':{'role':'assistant', 'content':'OK'}, 'finish_reason':'stop'}]}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            try: self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError): pass  # A cancelled probe closes its HTTP connection.

        def do_GET(self):
            if self.path.endswith('/models'):
                requests.append((self.path, self.headers.get('Authorization')))
                if self.path.startswith('/denied/'):
                    body = json.dumps({'error': {'message': 'model access denied; fixture-draft-key'}}).encode()
                    self.send_response(403); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(body)
                    return
                body = json.dumps({'data': [{'id': 'fixture-model'}, {'id': 'discovered-model'}, {'id': 'unchecked-model'}]}).encode()
                self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(body)
            else: super().do_GET()
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(Handler, directory=str(ROOT)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f'http://127.0.0.1:{server.server_port}'
    engine = os.environ.get('SAKURA_BROWSER_ENGINE', 'chromium')
    output = ROOT / 'temp/settings-contributions-qa' / engine; output.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix='sakura-contributions-') as temporary, sync_playwright() as pw:
            roots = RuntimeRoots(Path(temporary)/'distribution', Path(temporary)/'user')
            roots.user_root.mkdir()
            roots.distribution_root.mkdir()
            shutil.copy2(ROOT / "VERSION", roots.distribution_root / "VERSION")
            # Match desktop initialization instead of treating fixture config as a legacy install.
            (roots.user_root/'config').mkdir()
            for name in ('sakura_assistant', 'sakura_model_openai_compatible', 'sakura_screen_awareness'):
                shutil.copytree(ROOT/'plugins/builtin'/name, roots.distribution_root/'plugins/builtin'/name, ignore=shutil.ignore_patterns('__pycache__'))
            codex = roots.distribution_root/'plugins/builtin/sakura_codex'
            shutil.copytree(ROOT/'plugins/optional/sakura_codex', codex, ignore=shutil.ignore_patterns('__pycache__'))
            manifest = codex/'plugin.yaml'
            manifest.write_text(manifest.read_text().replace('enabled: false', 'enabled: true'))
            config = roots.user_root/'data/plugins'/OPENAI_SERVICE/'config.json'; config.parent.mkdir(parents=True)
            config.write_text(json.dumps({'profiles':[{'profileId':'fixture','label':'测试服务','base_url':origin+'/v1','api_key':'fixture-saved-key','timeout_seconds':60,'models':[{'modelId':'fixture-model','contextWindowTokens':96000}]}]}))
            ModelReferenceRepository(roots.user_root).save({'chat':{'serviceKey':OPENAI_SERVICE,'profileId':'fixture','modelId':'fixture-model'},'vision_chat':{'serviceKey':'','profileId':'','modelId':''}})
            common = ("pydantic", "pydantic_core", "typing_extensions", "annotated_types", "typing_inspection")
            for plugin_id, modules in (
                (OPENAI_SERVICE, common + ("openai", "httpx", "httpcore", "h11", "anyio", "sniffio", "idna", "certifi", "jiter", "distro", "tqdm", "socksio") + (("colorama",) if sys.platform == "win32" else ())),
                ("sakura.assistant.default", common + ("json_repair",)),
            ):
                deps = DistributionPaths(roots.distribution_root).plugin_dependency_root_for(plugin_id)
                deps.mkdir(parents=True)
                for name in modules:
                    spec = importlib.util.find_spec(name)
                    source = Path(next(iter(spec.submodule_search_locations))) if spec.submodule_search_locations else Path(spec.origin)
                    if source.is_dir(): shutil.copytree(source, deps/source.name, ignore=shutil.ignore_patterns('__pycache__'))
                    else: shutil.copy2(source, deps/source.name)
                (deps/'.sakura-dependencies.json').write_text(json.dumps({'schemaVersion':1,'kind':'requirements.txt','python':f'{sys.version_info.major}.{sys.version_info.minor}'}))
            shutil.copytree(DistributionPaths(roots.distribution_root).plugin_dependency_root_for(OPENAI_SERVICE),
                            DistributionPaths(roots.distribution_root).plugin_dependency_root_for('sakura.model.codex'))
            app = PluginApplicationHost(roots, 'journey', ToolRegistry())
            try:
                app.start(); assert app.wait_until_loaded(timeout=10)
                boundary = PluginSettingsBoundary('journey', 'a'*32, roots, application_provider=lambda:app)
                # Same neutral model boundary used by the desktop transport.
                model_boundary = ProviderSettingsBoundary('journey', 'a'*32, roots.user_root, plugin_application_provider=lambda:app)
                writes = []
                def invoke(command, params=None):
                    params = params or {}
                    if command == 'settings_plugins_get':
                        value=boundary.snapshot(); return {**value,'windowGeneration':1,'coreGenerationId':'journey'}
                    if command == 'settings_plugins_action': return boundary.action(params)
                    if command == 'settings_plugins_save': writes.append(params); return boundary.save(params)
                    if command == 'settings_provider_model_get': return {**model_boundary._snapshot(),'window_generation':1,'core_generation_id':'journey'}
                    if command == 'settings_provider_model_save': return model_boundary._save(params['draft'])
                    raise ValueError(command)
                snapshot=invoke('settings_plugins_get')
                assert all(p['state']=='active' for p in snapshot['plugins']), [(p['pluginId'],p['reasonCode']) for p in snapshot['plugins']]
                channel = os.environ.get('SAKURA_BROWSER_CHANNEL') or ('msedge' if sys.platform == 'win32' else None)
                browser = pw[engine].launch(channel=channel if engine == 'chromium' else None)
                errors = []
                host_page = browser.new_page(viewport={'width':1200,'height':800})
                host_page.on('pageerror', lambda error: errors.append(str(error)))
                check_provider_window(host_page, origin, output, invoke)
                release_test.set()
                page=browser.new_page(viewport={'width':1100,'height':850})
                page.on('pageerror',lambda error:errors.append(str(error)))
                page.expose_function('nativeInvoke',invoke)
                page.route('**/settings/settings.js',lambda route:route.fulfill(content_type='text/javascript',body=SCRIPT))
                csp = json.loads((ROOT/'desktop/src-tauri/tauri.conf.json').read_text(encoding="utf-8"))['app']['security']['csp']
                page.route('**/settings/', lambda route: route.fulfill(content_type='text/html',
                    headers={'Content-Security-Policy': csp}, body=(ROOT/'desktop/frontend/settings/index.html').read_text(encoding="utf-8")))
                page.goto(origin+'/desktop/frontend/settings/');page.wait_for_selector('body[data-ready="true"]')
                # 滚动到控件后立即打开菜单，随后仍能选中模型；再次滚动才关闭。
                page.evaluate("""async () => {
                  const {enhanceSelect}=await import('./select-control.js');
                  const container=document.createElement('div'); container.id='scroll-select-fixture';
                  container.style.cssText='position:fixed;top:100px;left:100px;width:300px;height:160px;overflow:auto;z-index:9999';
                  container.innerHTML='<div></div><select aria-label="滚动后选择模型"><option value="first">模型一</option><option value="second">模型二</option></select><div></div>';
                  for (const spacer of container.querySelectorAll(':scope > div')) spacer.style.height='250px';
                  document.body.append(container); enhanceSelect(container.querySelector('select'));
                  container.scrollTop=200; container.querySelector('button').click();
                }""")
                page.get_by_role('option',name='模型二',exact=True).click()
                expect(page.locator('#scroll-select-fixture select')).to_have_value('second')
                page.get_by_role('combobox',name='滚动后选择模型',exact=True).click()
                page.locator('#scroll-select-fixture').evaluate('element=>element.scrollTop=210')
                expect(page.get_by_role('combobox',name='滚动后选择模型',exact=True)).to_have_attribute('aria-expanded','false')
                page.locator('#scroll-select-fixture').evaluate('element=>element.remove()')
                expect(page.locator('[data-provider-field="api_key"]')).to_have_value('')
                page.screenshot(animations="disabled", path=str(output/'providers.png'))
                original=config.read_bytes()
                page.locator('[data-provider-field="base_url"]').fill(origin+'/draft/v1')
                page.locator('[data-provider-field="api_key"]').fill('fixture-draft-key')
                page.get_by_role('button',name='获取模型列表',exact=True).click()
                expect(page.locator('.model-picker-dialog')).to_be_visible()
                page.screenshot(animations="disabled", path=str(output/'discovery.png'))
                assert config.read_bytes()==original and not writes
                assert requests[-1]==('/draft/v1/models','Bearer fixture-draft-key')
                # A same-Core reload withdraws the old picker and its probe scope,
                # while preserving connection edits for the replacement component.
                app.reload_plugin(OPENAI_SERVICE)
                page.evaluate('feature.refreshCurrent()')
                expect(page.locator('.model-picker-dialog')).to_have_count(0)
                expect(page.locator('[data-provider-field="api_key"]')).to_have_value('fixture-draft-key')
                expect(page.locator('[data-provider-field="base_url"]')).to_have_value(origin+'/draft/v1')
                page.get_by_role('button',name='获取模型列表',exact=True).click()
                expect(page.locator('.model-picker-dialog')).to_be_visible()
                picker = page.get_by_role('dialog', name='获取到 3 个模型')
                picker.get_by_role('searchbox').fill('unchecked')
                expect(picker.get_by_role('checkbox')).to_have_count(1)
                picker.get_by_role('checkbox').uncheck()
                page.locator('.model-picker-dialog').get_by_role('button',name='添加',exact=True).click()
                expect(page.locator('.provider-model-row').filter(has_text='discovered-model')).to_be_visible()
                assert config.read_bytes()==original and not writes
                page.get_by_placeholder('手动添加模型 ID').fill('manual-model')
                page.locator('.provider-detail').get_by_role('button',name='添加',exact=True).click()
                expect(page.locator('.provider-model-row').filter(has_text='manual-model')).to_be_visible()
                page.locator('[data-provider-field="base_url"]').fill(origin+'/denied/v1')
                page.get_by_role('button',name='获取模型列表',exact=True).click()
                expect(page.locator('.sakura-error-dialog')).to_be_visible()
                page.locator('.sakura-error-dialog summary').click()
                expect(page.locator('.sakura-error-dialog pre')).to_contain_text('API HTTP 403: model access denied')
                expect(page.locator('.sakura-error-dialog pre')).not_to_contain_text('fixture-draft-key')
                page.screenshot(animations="disabled", path=str(output/'probe-error.png'))
                page.locator('.sakura-error-dialog').get_by_role('button', name='关闭', exact=True).click()
                page.locator('[data-provider-field="base_url"]').fill(origin+'/draft/v1')
                page.evaluate('window.lastError = null')
                page.evaluate("showPage('model')")
                page.locator('#page-model summary').click()
                expect(page.locator('[data-plugin-field="contextWindowTokens"]')).to_have_value('96000')
                expect(page.locator('[data-plugin-field="top_p"]')).to_have_value('1')
                expect(page.locator('[data-plugin-field="max_tokens"]')).to_have_value('2048')
                expect(page.locator('[data-slot-inherit="core:vision_chat"]')).to_be_checked()
                # 校验插件表单的整数、小数和步长输入。
                page.evaluate("""async () => {
                    const { createSettingsForm } = await import('./settings-form.js');
                    const fields = [
                        { key: 'decimal', type: 'number', minimum: 0, maximum: 1 },
                        { key: 'nullableStep', type: 'number', step: null },
                        { key: 'integer', type: 'integer', minimum: 0 },
                        { key: 'decimalStep', type: 'number', minimum: 0, step: 0.25 },
                        { key: 'integerStep', type: 'integer', minimum: 0, step: 2 },
                    ];
                    window.numericValues = { decimal: 0.5, nullableStep: 0.5,
                        integer: 2, decimalStep: 0.5, integerStep: 2 };
                    window.numericForm = createSettingsForm({ document,
                        plugin: { id: 'numeric-fixture' },
                        section: { section_id: 'numeric', fields },
                        read: key => numericValues[key],
                        write: (key, value) => { numericValues[key] = value; },
                        enhanceSelect: () => {},
                    });
                    document.getElementById('page-model').append(numericForm.element);
                }""")
                for key in ('decimal', 'nullableStep', 'integer', 'decimalStep', 'integerStep'):
                    control = page.locator(f'[data-plugin-field="{key}"]')
                    assert control.evaluate('(input) => input.checkValidity()'), key
                for key, value, reason in (
                    ('decimal', '1.1', 'rangeOverflow'),
                    ('decimal', '-0.1', 'rangeUnderflow'),
                    ('integer', '0.5', 'stepMismatch'),
                    ('decimalStep', '0.3', 'stepMismatch'),
                    ('integerStep', '3', 'stepMismatch'),
                ):
                    control = page.locator(f'[data-plugin-field="{key}"]')
                    control.fill(value)
                    assert control.evaluate('(input) => !input.checkValidity()')
                    assert control.evaluate('(input, reason) => input.validity[reason]', reason)
                    control.fill('2' if key in ('integer', 'integerStep') else '0.5')
                page.locator('[data-plugin-field="decimal"]').fill('0.375')
                assert page.evaluate('numericValues.decimal') == 0.375
                page.screenshot(animations="disabled", path=str(output/'model.png'))
                page.evaluate("showPage('interaction')")
                page.screenshot(animations="disabled", path=str(output/'interaction.png'))
                page.locator('[data-plugin-field="checkIntervalMinutes"]').fill('25')
                enabled = page.locator('[data-plugin-field="enabled"]')
                enabled.uncheck()
                for key in ('checkIntervalMinutes', 'cooldownMinutes', 'batchLimit', 'resolution'):
                    expect(page.locator(f'[data-plugin-field="{key}"]')).to_be_disabled()
                expect(page.get_by_role('combobox', name='截图分辨率', exact=True)).to_be_disabled()
                enabled.check()
                for key in ('checkIntervalMinutes', 'cooldownMinutes', 'batchLimit', 'resolution'):
                    expect(page.locator(f'[data-plugin-field="{key}"]')).to_be_enabled()
                expect(page.get_by_role('combobox', name='截图分辨率', exact=True)).to_be_enabled()
                expect(page.locator('[data-plugin-field="checkIntervalMinutes"]')).to_have_value('25')
                page.locator('#applyButton').click()
                expect(page.locator('#applyButton')).to_be_disabled()
                assert not page.evaluate('window.lastError'), page.evaluate('window.lastError')
                saved=json.loads(config.read_text(encoding='utf-8'))['profiles'][0]
                assert saved['api_key']=='fixture-draft-key' and saved['base_url']==origin+'/draft/v1'
                assert [m['modelId'] for m in saved['models']]==['fixture-model','discovered-model','manual-model']
                assert saved['models'][0]['contextWindowTokens']==96000
                assert page.evaluate('numericValues.decimal') == 0.375
                page.evaluate("showPage('model')")
                page.locator('[data-slot-model="core:chat"]').select_option('manual-model', force=True)
                page.evaluate("showPage('providers')")
                page.get_by_role('button', name='移除 manual-model', exact=True).click()
                warning = page.locator('#modelSelectionWarnings')
                page.get_by_role('button', name='1 项模型引用失效').click()
                expect(warning).to_be_visible()
                expect(warning).to_contain_text('manual-model')
                expect(warning).to_contain_text('对话模型')
                page.screenshot(animations="disabled", path=str(output/'removed-model.png'))
                previous_writes = len(writes)
                page.locator('#applyButton').click()
                expect(page.locator('#page-model')).to_be_visible()
                expect(page.get_by_role('combobox', name='对话模型', exact=True)).to_be_focused()
                expect(page.locator('#page-model .model-slot-issue')).to_contain_text('manual-model')
                assert len(writes) == previous_writes
                assert not page.evaluate('window.lastError'), page.evaluate('window.lastError')
                page.screenshot(animations="disabled", path=str(output/'model-selection-recovery.png'))
                page.locator('[data-slot-model="core:chat"]').select_option('discovered-model', force=True)
                page.locator('#applyButton').click()
                expect(page.locator('#applyButton')).to_be_disabled()
                assert model_boundary._snapshot()['model_slots'][0]['selection']['modelId'] == 'discovered-model'
                saved = json.loads(config.read_text(encoding='utf-8'))['profiles'][0]
                assert [m['modelId'] for m in saved['models']] == ['fixture-model', 'discovered-model']
                assert saved['api_key'] == 'fixture-draft-key'
                page.evaluate("showPage('providers')")
                page.get_by_role('button', name='移除 discovered-model', exact=True).click()
                page.get_by_role('button', name='1 项模型引用失效').click()
                expect(warning).to_be_visible()
                warning.get_by_role('button').click()
                expect(page.get_by_role('combobox', name='对话模型', exact=True)).to_be_focused()
                page.locator('#applyButton').click()
                expect(page.locator('#applyButton')).to_be_disabled()
                assert model_boundary._snapshot()['model_slots'][0]['selection']['modelId'] == 'discovered-model'
                assert not page.evaluate('window.lastError'), page.evaluate('window.lastError')
                page.evaluate("""async () => {
                  const {importPluginModule} = await import('../core/plugin-module-loader.js');
                  const playback = await importPluginModule(await (await fetch('/plugins/builtin/sakura_tts_hub/frontend/playback.mjs')).text());
                  const calls=[], events=new Map();
                  const tts=playback.createTtsController({invoke:async(name,args)=>{calls.push(name);return {};},
                    listen:async(name,handler)=>{events.set(name,handler);return ()=>events.delete(name);},errorText:String});
                  await tts.start(); tts.beginReply('browser-module-playback',[]); tts.cancel(); tts.dispose();
                  if(events.size || !calls.includes('tts_cancel_synthesis')) throw new Error('playback module lifecycle failed');
                  const input=await importPluginModule(await (await fetch('/plugins/builtin/sakura_asr_hub/frontend/input.js')).text());
                  const values={selectedProviderId:'fixture.asr',inputDeviceId:'disconnected'};
                  const lifetime=new AbortController();
                  const asr=await input.mount({document,signal:lifetime.signal,
                    importModule:path=>import(new URL('../'+path,location.href)),
                    invoke:async name=>name==='settings_asr_get'?{providers:[{providerId:'fixture.asr',label:'ASR'}]}:
                      {devices:[{id:'usb',label:'USB'}],defaultDeviceId:'usb'},listen:async()=>()=>{},
                    read:key=>values[key],write:(key,value)=>values[key]=value,
                    enhanceSelect(){},refreshSelect(){},onError:error=>{throw error;}});
                  document.body.append(asr.element); asr.update();
                  const device=asr.element.querySelector('[aria-label="麦克风"]');
                  await new Promise(resolve=>{
                    const observer=new MutationObserver(ready);
                    function ready(){if([...device.options].some(option=>option.value==='usb')){observer.disconnect();resolve();}}
                    observer.observe(device,{childList:true});ready();
                  });
                  device.value='usb'; device.dispatchEvent(new Event('change'));
                  if(values.inputDeviceId!=='usb') throw new Error('device draft not owned by module');
                  lifetime.abort(); asr.dispose();
                }""")
                assert not errors, errors
                page.evaluate('numericForm.dispose();feature.dispose();models.dispose()');browser.close()
            finally: app.close()
    finally: release_test.set(); server.shutdown(); server.server_close()
    print('Settings contribution journey passed; screenshots:', output)

if __name__=='__main__': run()
