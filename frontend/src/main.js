import { createApp } from 'vue'
import './style.css'

const component = import.meta.env.VITE_MONITOR_ONLY === '1'
  ? import('./MonitorApp.vue')
  : import('./App.vue')
component.then(({ default: App }) => createApp(App).mount('#app'))
