import { createApp } from 'vue';
import App from './App.vue';
import { createRum, rumKey } from './rum.js';
import './style.css';
const app = createApp(App);
const rum = createRum();
app.provide(rumKey, rum);
// Begin loading before mount, but never await telemetry to render or restore login.
void rum.start(app);
app.mount('#app');
