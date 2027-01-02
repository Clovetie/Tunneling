/* UI Designer browser workspace. The server owns documents and Studio writes;
   this file owns only the editable preview and its structured logic interpreter. */
(function () {
  'use strict';

  const state = {
    document: null,
    selectedId: null,
    mode: 'edit',
    contentHash: '',
    logicSource: '',
    rasterized: [],
    timers: [],
    loaded: false,
  };

  const byId = id => document.getElementById(id);
  const clone = value => JSON.parse(JSON.stringify(value));
  const status = (message, kind) => {
    const box = byId('designer-status');
    if (!box) return;
    box.textContent = message || '';
    box.className = 'designer-status' + (kind ? ' ' + kind : '');
  };
  const toast = message => {
    const box = byId('designer-toast');
    if (!box) return;
    box.textContent = message;
    box.hidden = false;
    window.setTimeout(() => { box.hidden = true; }, 2200);
  };

  async function request(action, payload) {
    const body = Object.assign({ action }, payload || {});
    const fetcher = typeof window.apiFetch === 'function' ? window.apiFetch : null;
    if (!fetcher) throw new Error('The bridge API is not available yet.');
    const response = await fetcher('/api/designer', {
      method: 'POST',
      body: JSON.stringify(body),
    });
    let data;
    try { data = await response.json(); } catch (_) { data = { error: 'Bridge returned invalid JSON.' }; }
    if (!response.ok) throw new Error(data.error || ('HTTP ' + response.status));
    return data;
  }

  function selectedLayer() {
    if (!state.document) return null;
    return state.document.layers.find(layer => layer.id === state.selectedId) || null;
  }

  function layerByReference(reference) {
    if (!state.document) return null;
    return state.document.layers.find(layer => layer.id === reference || layer.name === reference) || null;
  }

  function nextId(prefix) {
    return prefix + '_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 7);
  }

  function defaultDocument() {
    return {
      schema: 'arena-ui-designer/1', id: nextId('designer'), name: 'DesignerGui',
      description: '', sourcePrompt: '', width: 960, height: 540, background: '#0F172A',
      layers: [
        { id: 'main', name: 'MainPanel', type: 'Frame', text: '', x: 48, y: 48, w: 520, h: 220,
          background: '#1E293B', textColor: '#F8FAFC', fontSize: 18, radius: 16, opacity: 1,
          visible: true, effects: [{ type: 'innerShadow', value: 8 }],
          animation: { preset: 'fadeIn', duration: 0.4, delay: 0, loop: false }, logic: [] },
        { id: 'title', name: 'Title', type: 'TextLabel', text: 'Your screen', x: 72, y: 76, w: 440, h: 48,
          background: '#1E293B', textColor: '#F8FAFC', fontSize: 28, radius: 0, opacity: 1,
          visible: true, effects: [], animation: { preset: 'none', duration: 0.4, delay: 0, loop: false }, logic: [] },
        { id: 'action', name: 'ActionButton', type: 'TextButton', text: 'Continue', x: 72, y: 164, w: 180, h: 50,
          background: '#2563EB', textColor: '#FFFFFF', fontSize: 18, radius: 10, opacity: 1,
          visible: true, effects: [], animation: { preset: 'pulse', duration: 1.2, delay: 0, loop: true }, logic: [] },
      ],
      logicBlocks: [], updatedAt: new Date().toISOString(),
    };
  }

  function effectStyle(element, layer) {
    let shadow = '';
    let filter = '';
    let background = layer.background;
    (layer.effects || []).forEach(effect => {
      if (effect.type === 'innerShadow') {
        shadow += 'inset 0 0 ' + Math.max(2, effect.value) + 'px #0009 ';
      } else if (effect.type === 'dropShadow') {
        shadow += '0 ' + Math.max(2, effect.value / 2) + 'px ' + effect.value + 'px #0008 ';
      } else if (effect.type === 'glow') {
        shadow += '0 0 ' + effect.value + 'px ' + layer.background + ' ';
      } else if (effect.type === 'blur' || effect.type === 'backgroundBlur') {
        filter += 'blur(' + Math.min(12, effect.value / 3) + 'px) ';
      } else if (effect.type === 'blendMode') {
        element.style.mixBlendMode = effect.value;
      } else if (effect.type === 'gradient') {
        background = 'linear-gradient(135deg,' + layer.background + ',' + effect.value + ')';
      }
    });
    if (shadow) element.style.boxShadow = shadow.trim();
    if (filter) element.style.filter = filter.trim();
    element.style.background = background;
  }

  function animateLayer(element, layer) {
    if (!element.animate || !layer.animation || layer.animation.preset === 'none') return;
    const preset = layer.animation.preset;
    const duration = Math.max(50, layer.animation.duration * 1000);
    const delay = layer.animation.delay * 1000;
    const iterations = layer.animation.loop ? Infinity : 1;
    let frames = null;
    if (preset === 'fadeIn') frames = [{ opacity: 0 }, { opacity: layer.opacity }];
    if (preset === 'slideIn') frames = [{ transform: 'translateY(18px)', opacity: 0 }, { transform: 'translateY(0)', opacity: layer.opacity }];
    if (preset === 'pulse') frames = [{ transform: 'scale(1)' }, { transform: 'scale(1.035)' }, { transform: 'scale(1)' }];
    if (preset === 'coinShower') frames = [{ transform: 'translateY(-12px)' }, { transform: 'translateY(12px)' }, { transform: 'translateY(-12px)' }];
    if (frames) element.animate(frames, { duration, delay, iterations, easing: 'ease-out' });
    if (preset === 'typewriter') {
      const full = layer.text || '';
      let count = 0;
      element.textContent = '';
      const timer = window.setInterval(() => {
        count += 1;
        element.textContent = full.slice(0, count);
        if (count >= full.length) window.clearInterval(timer);
      }, Math.max(20, duration / Math.max(1, full.length)));
      state.timers.push(timer);
    }
  }

  function runAction(action) {
    const target = layerByReference(action.target);
    const element = target ? byId('designer-layer-' + target.id) : null;
    if (action.action === 'notify') {
      status(action.value || 'Designer action', 'success');
      return;
    }
    if (!target || !element) return;
    if (action.action === 'show' || action.action === 'openShop') {
      element.classList.remove('designer-hidden');
    } else if (action.action === 'hide' || action.action === 'closeShop') {
      element.classList.add('designer-hidden');
    } else if (action.action === 'toggle') {
      const visible = typeof action.value === 'boolean' ? action.value : element.classList.contains('designer-hidden');
      element.classList.toggle('designer-hidden', !visible);
    } else if (action.action === 'setText') {
      element.textContent = action.value || '';
    } else if (action.action === 'playAnimation') {
      animateLayer(element, Object.assign({}, target, { animation: { preset: action.value, duration: 0.35, delay: 0, loop: false } }));
    }
  }

  function runBlocks(blocks) {
    (blocks || []).forEach(block => (block.actions || []).forEach(runAction));
  }

  function startPlayback() {
    stopPlayback();
    if (!state.document) return;
    const blocks = (state.document.logicBlocks || []).slice();
    state.document.layers.forEach(layer => (layer.logic || []).forEach(block => blocks.push(block)));
    blocks.filter(block => block.trigger === 'on_start').forEach(runBlocks);
    blocks.filter(block => block.trigger === 'timer').forEach(block => {
      const timer = window.setTimeout(() => runBlocks(block.actions), Math.max(100, block.delay * 1000));
      state.timers.push(timer);
    });
  }

  function stopPlayback() {
    state.timers.forEach(timer => {
      window.clearTimeout(timer);
      window.clearInterval(timer);
    });
    state.timers = [];
    const screen = byId('designer-screen');
    if (screen && typeof screen.querySelectorAll === 'function') {
      screen.querySelectorAll('.designer-layer').forEach(element => {
        if (typeof element.getAnimations === 'function') element.getAnimations().forEach(animation => animation.cancel());
      });
    }
  }

  function selectLayer(layerId) {
    state.selectedId = layerId;
    render();
  }

  function makeLayerElement(layer) {
    const tag = layer.type === 'TextButton' || layer.type === 'ImageButton' ? 'button' : 'div';
    const element = document.createElement(tag);
    element.id = 'designer-layer-' + layer.id;
    element.dataset.layerId = layer.id;
    element.className = 'designer-layer designer-editable' +
      (layer.type === 'TextLabel' ? ' designer-text' : '') +
      (layer.type === 'TextButton' || layer.type === 'ImageButton' ? ' designer-button' : '') +
      (layer.type === 'ImageLabel' || layer.type === 'ImageButton' ? ' designer-image' : '') +
      (!layer.visible ? ' designer-hidden' : '') +
      (state.selectedId === layer.id && state.mode === 'edit' ? ' designer-selected' : '') +
      (state.mode === 'play' ? ' designer-playing' : '');
    element.style.left = layer.x + 'px';
    element.style.top = layer.y + 'px';
    element.style.width = layer.w + 'px';
    element.style.height = layer.h + 'px';
    element.style.opacity = layer.opacity;
    element.style.borderRadius = layer.radius + 'px';
    element.style.color = layer.textColor;
    element.style.fontSize = layer.fontSize + 'px';
    if (tag === 'button') element.type = 'button';
    element.textContent = layer.text || '';
    effectStyle(element, layer);
    if (layer.image) element.style.backgroundImage = 'url("' + layer.image + '")';
    element.addEventListener('click', event => {
      event.stopPropagation();
      if (state.mode === 'edit') selectLayer(layer.id);
      else {
        const blocks = (state.document.logicBlocks || []).concat(layer.logic || [])
          .filter(block => block.trigger === 'button_pressed' && (block.source === layer.id || block.source === layer.name));
        runBlocks(blocks);
      }
    });
    if (state.mode === 'edit') element.addEventListener('pointerdown', event => startDrag(event, layer, element));
    if (state.mode === 'play') animateLayer(element, layer);
    return element;
  }

  function startDrag(event, layer, element) {
    if (event.button !== 0) return;
    event.preventDefault();
    state.selectedId = layer.id;
    document.querySelectorAll('.designer-layer.designer-selected').forEach(item => item.classList.remove('designer-selected'));
    element.classList.add('designer-selected');
    const startX = event.clientX;
    const startY = event.clientY;
    const originX = layer.x;
    const originY = layer.y;
    const move = moveEvent => {
      layer.x = Math.round(originX + moveEvent.clientX - startX);
      layer.y = Math.round(originY + moveEvent.clientY - startY);
      element.style.left = layer.x + 'px';
      element.style.top = layer.y + 'px';
    };
    const up = () => {
      document.removeEventListener('pointermove', move);
      document.removeEventListener('pointerup', up);
      render();
      status('Layer moved. Save to keep the change.', '');
    };
    document.addEventListener('pointermove', move);
    document.addEventListener('pointerup', up);
  }

  function render() {
    const screen = byId('designer-screen');
    if (!screen || !state.document) return;
    const doc = state.document;
    screen.replaceChildren();
    screen.style.width = doc.width + 'px';
    screen.style.height = doc.height + 'px';
    screen.style.background = doc.background;
    doc.layers.forEach(layer => screen.appendChild(makeLayerElement(layer)));
    const modeLabel = byId('designer-mode-label');
    if (modeLabel) modeLabel.textContent = state.mode === 'play' ? 'Playing logic and motion' : 'Editing layers';
    renderInspector();
    renderBlocks();
  }

  function setValue(id, value) {
    const element = byId(id);
    if (element) element.value = value == null ? '' : value;
  }

  function renderInspector() {
    const layer = selectedLayer();
    const selection = byId('designer-selection');
    if (selection) selection.textContent = layer ? layer.name + ' (' + layer.type + ')' : 'Select a layer on the canvas.';
    ['name', 'text', 'x', 'y', 'w', 'h', 'fontSize', 'radius'].forEach(key => {
      setValue('designer-layer-' + key, layer ? layer[key] : '');
    });
    setValue('designer-layer-background', layer ? layer.background : '#172033');
    setValue('designer-layer-textColor', layer ? layer.textColor : '#F8FAFC');
    const effect = byId('designer-layer-effect');
    if (effect) effect.value = layer && layer.effects.length ? layer.effects[0].type : 'none';
    const animation = byId('designer-layer-animation');
    if (animation) animation.value = layer ? layer.animation.preset : 'none';
    const visible = byId('designer-layer-visible');
    if (visible) visible.checked = layer ? layer.visible : true;
  }

  function renderBlocks() {
    const box = byId('designer-blocks');
    if (!box || !state.document) return;
    box.replaceChildren();
    const blocks = (state.document.logicBlocks || []).slice();
    state.document.layers.forEach(layer => (layer.logic || []).forEach(block => blocks.push({ block, layer })));
    if (!blocks.length) {
      const empty = document.createElement('div');
      empty.className = 'designer-stage-note';
      empty.textContent = 'No logic blocks yet. Select a button and add one.';
      box.appendChild(empty);
      return;
    }
    blocks.forEach(entry => {
      const block = entry.block || entry;
      const layer = entry.layer;
      const row = document.createElement('div');
      row.className = 'designer-block';
      const label = document.createElement('span');
      label.textContent = (layer ? layer.name + ': ' : '') + block.trigger + ' -> ' + block.actions.map(action => action.action).join(', ');
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.textContent = 'Remove';
      remove.addEventListener('click', () => removeBlock(layer ? layer.id : '', block.id));
      row.appendChild(label);
      row.appendChild(remove);
      box.appendChild(row);
    });
  }

  function removeBlock(layerId, blockId) {
    if (!state.document) return;
    if (layerId) {
      const layer = state.document.layers.find(item => item.id === layerId);
      if (layer) layer.logic = layer.logic.filter(block => block.id !== blockId);
    } else {
      state.document.logicBlocks = state.document.logicBlocks.filter(block => block.id !== blockId);
    }
    render();
    refreshPreview();
  }

  function renderInspectorFromForm() {
    const layer = selectedLayer();
    if (!layer) return status('Select a layer first.', 'error');
    const values = {
      name: byId('designer-layer-name').value.trim(),
      text: byId('designer-layer-text').value,
      x: Number(byId('designer-layer-x').value), y: Number(byId('designer-layer-y').value),
      w: Number(byId('designer-layer-w').value), h: Number(byId('designer-layer-h').value),
      fontSize: Number(byId('designer-layer-fontSize').value), radius: Number(byId('designer-layer-radius').value),
      background: byId('designer-layer-background').value,
      textColor: byId('designer-layer-textColor').value,
      visible: byId('designer-layer-visible').checked,
    };
    if (!values.name || !Number.isFinite(values.x) || !Number.isFinite(values.y) || values.w < 8 || values.h < 8) {
      return status('Check the layer name, position, and minimum size.', 'error');
    }
    Object.assign(layer, values);
    const effect = byId('designer-layer-effect').value;
    layer.effects = effect === 'none' ? [] : [{ type: effect, value: effect === 'blendMode' ? 'normal' : effect === 'gradient' ? '#7C3AED' : 12 }];
    layer.animation = Object.assign({}, layer.animation, { preset: byId('designer-layer-animation').value });
    render();
    refreshPreview();
    status('Layer changes applied to the preview.', 'success');
  }

  async function refreshPreview() {
    if (!state.document) return;
    try {
      const result = await request('preview', { document: state.document });
      state.document = result.document;
      state.contentHash = result.contentHash;
      state.logicSource = result.logicSource || '';
      state.rasterized = result.rasterized || [];
      setValue('designer-luau', state.logicSource || '-- Add a logic block to generate Luau.');
      const raster = byId('designer-raster-list');
      if (raster) raster.textContent = state.rasterized.length ?
        state.rasterized.length + ' layer(s) will be preserved as PNG images in Studio.' :
        'Native Roblox instances are used for this design.';
      render();
      status('Preview refreshed. Click Play preview to run button logic.', 'success');
    } catch (error) { status(error.message, 'error'); }
  }

  async function loadDocument(documentId) {
    try {
      const result = await request('get', { documentId });
      state.document = result.document;
      state.contentHash = result.contentHash || '';
      state.selectedId = state.document.layers[0] ? state.document.layers[0].id : null;
      state.mode = 'edit';
      render();
      await refreshPreview();
    } catch (error) { status(error.message, 'error'); }
  }

  async function refreshDocuments(selectedId) {
    try {
      const result = await request('list');
      const select = byId('designer-documents');
      if (select) {
        select.replaceChildren();
        (result.documents || []).forEach(document => {
          const option = document.createElement('option');
          option.value = document.id;
          option.textContent = document.name + ' (' + document.layerCount + ' layers)';
          select.appendChild(option);
        });
        if (selectedId) select.value = selectedId;
      }
      return result.documents || [];
    } catch (error) { status(error.message, 'error'); return []; }
  }

  async function activate() {
    if (state.loaded) {
      if (state.document) render();
      return;
    }
    state.loaded = true;
    const documents = await refreshDocuments();
    if (documents.length) await loadDocument(documents[0].id);
    else {
      state.document = defaultDocument();
      state.selectedId = 'main';
      render();
      status('New local draft. Save it to the bridge or generate a layout.', '');
    }
  }

  async function designerNew() {
    try {
      const result = await request('create', { name: 'DesignerGui' });
      state.document = result.document;
      state.contentHash = result.contentHash;
      state.selectedId = state.document.layers[0].id;
      await refreshDocuments(state.document.id);
      render();
      await refreshPreview();
      toast('New Designer document created.');
    } catch (error) { status(error.message, 'error'); }
  }

  async function designerGenerate() {
    const prompt = byId('designer-prompt') ? byId('designer-prompt').value : '';
    const preset = byId('designer-preset') ? byId('designer-preset').value : '';
    try {
      status('Interpreting the screen description...', '');
      const result = await request('generate', { prompt, preset, name: 'DesignerGui', save: true });
      state.document = result.document;
      state.contentHash = result.contentHash;
      state.selectedId = state.document.layers[0].id;
      await refreshDocuments(state.document.id);
      render();
      await refreshPreview();
      toast('Editable layout generated.');
    } catch (error) { status(error.message, 'error'); }
  }

  async function designerSave() {
    if (!state.document) return;
    try {
      const result = await request('save', { document: state.document, expectedHash: state.contentHash || undefined });
      state.document = result.document;
      state.contentHash = result.contentHash;
      await refreshDocuments(state.document.id);
      status('Design saved to the bridge.', 'success');
      toast('Design saved.');
    } catch (error) { status(error.message, 'error'); }
  }

  async function designerImport() {
    const raw = window.prompt('Paste an exported Designer JSON document:');
    if (!raw) return;
    try {
      const result = await request('import', { json: raw });
      state.document = result.document;
      state.contentHash = result.contentHash;
      state.selectedId = state.document.layers[0].id;
      await refreshDocuments(state.document.id);
      render();
      await refreshPreview();
      toast('Designer JSON imported.');
    } catch (error) { status(error.message, 'error'); }
  }

  function downloadText(filename, text, type) {
    if (typeof Blob === 'undefined' || !window.URL || !window.URL.createObjectURL) return false;
    const url = window.URL.createObjectURL(new Blob([text], { type }));
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    link.click();
    window.setTimeout(() => window.URL.revokeObjectURL(url), 1000);
    return true;
  }

  async function designerExport() {
    if (!state.document) return;
    try {
      const result = await request('export', { document: state.document, format: 'json' });
      setValue('designer-export-json', result.json);
      const downloaded = downloadText(state.document.name + '.designer.json', result.json, 'application/json');
      status(downloaded ? 'JSON export downloaded. The same document can be imported again.' : 'JSON export is ready in the export box.', 'success');
    } catch (error) { status(error.message, 'error'); }
  }

  async function designerExportLuau() {
    if (!state.document) return;
    try {
      const result = await request('export', { document: state.document, format: 'luau' });
      const source = result.logicSource || result.luau || '';
      setValue('designer-luau', source || '-- No logic or animation blocks to export.');
      const downloaded = downloadText(state.document.name + '.lua', source, 'text/plain;charset=utf-8');
      status(downloaded ? 'Luau LocalScript downloaded.' : 'Generated Luau is ready in the export box.', 'success');
    } catch (error) { status(error.message, 'error'); }
  }

  function designerAddLayer(type) {
    if (!state.document) state.document = defaultDocument();
    const index = state.document.layers.length + 1;
    const layer = {
      id: nextId('layer'), name: type + index, type, text: type === 'TextButton' ? 'Button' : type === 'TextLabel' ? 'Label' : '',
      x: 80 + (index % 3) * 24, y: 80 + (index % 5) * 32, w: type === 'Frame' ? 280 : 180, h: type === 'Frame' ? 160 : 48,
      background: type === 'TextButton' || type === 'ImageButton' ? '#2563EB' : '#1E293B', textColor: '#F8FAFC',
      fontSize: 18, radius: 10, opacity: 1, visible: true, effects: [],
      animation: { preset: 'none', duration: 0.4, delay: 0, loop: false }, logic: [],
    };
    state.document.layers.push(layer);
    state.selectedId = layer.id;
    render();
    refreshPreview();
  }

  function designerDeleteLayer() {
    const layer = selectedLayer();
    if (!layer || !state.document) return;
    if (state.document.layers.length <= 1) return status('Keep at least one layer in the document.', 'error');
    if (typeof window.confirm === 'function' && !window.confirm('Delete ' + layer.name + '?')) return;
    state.document.layers = state.document.layers.filter(item => item.id !== layer.id);
    state.document.logicBlocks = (state.document.logicBlocks || []).filter(block =>
      block.source !== layer.id && !(block.actions || []).some(action => action.target === layer.id || action.target === layer.name));
    state.selectedId = state.document.layers[0] ? state.document.layers[0].id : null;
    render();
    refreshPreview();
  }

  function designerDuplicateLayer() {
    const layer = selectedLayer();
    if (!layer || !state.document) return;
    const copy = clone(layer);
    copy.id = nextId('layer');
    copy.name = layer.name + 'Copy';
    copy.x += 20;
    copy.y += 20;
    copy.logic = (copy.logic || []).map(block => Object.assign({}, block, { id: nextId('block') }));
    state.document.layers.push(copy);
    state.selectedId = copy.id;
    render();
    refreshPreview();
  }

  function designerApplyEffectPreset() {
    const layer = selectedLayer() || (state.document && state.document.layers.find(item => item.type === 'Frame'));
    if (!layer) return status('Add a layer before choosing an effect preset.', 'error');
    const preset = byId('designer-effect-preset').value;
    const presets = {
      none: [], glass: [{ type: 'backgroundBlur', value: 18 }, { type: 'innerShadow', value: 6 }],
      neon: [{ type: 'glow', value: 14 }], shadow: [{ type: 'innerShadow', value: 8 }, { type: 'dropShadow', value: 12 }],
      blend: [{ type: 'blendMode', value: 'overlay' }],
    };
    layer.effects = clone(presets[preset] || []);
    render();
    refreshPreview();
  }

  function designerAddBlock() {
    const layer = selectedLayer();
    if (!state.document || !layer) return status('Select a layer before adding logic.', 'error');
    const trigger = byId('designer-block-trigger').value;
    const actionName = byId('designer-block-action').value;
    const targetReference = byId('designer-block-target').value.trim();
    const value = byId('designer-block-value').value;
    const action = { action: actionName };
    if (actionName !== 'notify') {
      if (!targetReference) return status('Enter the target layer id or name.', 'error');
      const target = layerByReference(targetReference);
      if (!target) return status('The logic target does not exist.', 'error');
      action.target = target.id;
    }
    if (actionName === 'setText' || actionName === 'notify') action.value = value;
    if (actionName === 'playAnimation') action.value = value || 'fadeIn';
    if (actionName === 'toggle' && value === 'true') action.value = true;
    if (actionName === 'toggle' && value === 'false') action.value = false;
    const block = { id: nextId('block'), trigger, source: trigger === 'button_pressed' ? layer.id : '', actions: [action] };
    if (trigger === 'timer') block.delay = Number(byId('designer-block-delay').value) || 1;
    if (trigger === 'button_pressed') layer.logic = (layer.logic || []).concat([block]);
    else state.document.logicBlocks = (state.document.logicBlocks || []).concat([block]);
    render();
    refreshPreview();
  }

  function designerMode(mode) {
    state.mode = mode === 'play' ? 'play' : 'edit';
    stopPlayback();
    render();
    if (state.mode === 'play') {
      startPlayback();
      status('Play preview running. Buttons execute their structured logic.', 'success');
    } else status('Edit mode. Drag layers to position them.', '');
  }

  async function designerSend() {
    if (!state.document) return;
    const output = byId('designer-send-out');
    if (output) output.textContent = 'Saving and sending to Studio...';
    try {
      const saved = await request('save', { document: state.document, expectedHash: state.contentHash || undefined });
      state.document = saved.document;
      state.contentHash = saved.contentHash;
      const parent = byId('designer-parent') ? byId('designer-parent').value.trim() || 'StarterGui' : 'StarterGui';
      const result = await request('send', { documentId: state.document.id, parent });
      if (output) output.textContent = JSON.stringify(result, null, 2);
      if (result.ok) {
        status('Sent to ' + result.studioPath + '. Review the UI in Studio and run Play Solo.', 'success');
        toast('Sent to Studio.');
      } else if (result.installedInStudio) {
        status('The ScreenGui was built, but one or more effect images need attention. Review the send receipt.', 'error');
      } else {
        status(result.error || 'Studio did not accept the design.', 'error');
      }
    } catch (error) {
      if (output) output.textContent = error.message;
      status(error.message, 'error');
    }
  }

  async function timeRequest(action) {
    const fetcher = typeof window.apiFetch === 'function' ? window.apiFetch : null;
    if (!fetcher) throw new Error('The bridge API is not available yet.');
    const response = await fetcher('/api/developer/time', { method: 'POST', body: JSON.stringify({ action }) });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || ('HTTP ' + response.status));
    return data;
  }

  function renderTime(data) {
    const box = byId('developer-time');
    if (box && data) {
      const seconds = Math.max(0, Math.floor(data.elapsedSeconds || 0));
      box.textContent = String(Math.floor(seconds / 3600)).padStart(2, '0') + ':' +
        String(Math.floor((seconds % 3600) / 60)).padStart(2, '0') + ':' + String(seconds % 60).padStart(2, '0');
    }
    const label = byId('developer-time-state');
    if (label && data) label.textContent = data.running ? 'Tracking Studio time' : 'Timer stopped';
  }

  async function developerTime(action) {
    try { renderTime(await timeRequest(action)); }
    catch (error) { status(error.message, 'error'); }
  }
  async function developerTimeStatus() {
    try { renderTime(await timeRequest('status')); }
    catch (error) { status(error.message, 'error'); }
  }

  const actions = {
    designerNew, designerGenerate, designerSave, designerImport, designerExport, designerExportLuau,
    designerAddLayer, designerDeleteLayer, designerDuplicateLayer, designerApplyEffectPreset,
    designerAddBlock, designerMode, designerSend, designerPreview: refreshPreview,
    designerApplyInspector: renderInspectorFromForm,
    designerLoadDocument: () => {
      const select = byId('designer-documents');
      if (select && select.value) loadDocument(select.value);
    },
    developerTimeStart: () => developerTime('start'),
    developerTimeStop: () => developerTime('stop'),
    developerTimeReset: () => developerTime('reset'),
    developerTimeStatus,
  };
  Object.assign(window, actions);
  window.UIDesigner = { activate, state, render, refreshPreview, loadDocument };
}());
