import { ConfigProvider, App as AntApp } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { RouterProvider } from 'react-router-dom'
import dayjs from 'dayjs'
import 'dayjs/locale/zh-cn'
import { router } from '@/router'
import '@/styles/global.css'
import '@/styles/enterprise.css'

dayjs.locale('zh-cn')

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      // 方案原则 P1「配置即生效」：权限类数据不做长期缓存
      staleTime: 0,
      retry: 1,
      refetchOnWindowFocus: false,
    },
  },
})

export default function App() {
  return (
    <ConfigProvider
      locale={zhCN}
      theme={{
        token: {
          colorPrimary: '#2f5bea',
          colorSuccess: '#16866a',
          colorWarning: '#c47b12',
          colorError: '#d94b52',
          colorText: '#17233c',
          colorTextSecondary: '#68738a',
          colorBgLayout: '#f5f7fa',
          colorBorderSecondary: '#e5eaf1',
          borderRadius: 6,
          controlHeight: 34,
          fontFamily: "-apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif",
        },
        components: {
          Layout: { headerHeight: 56, siderBg: '#ffffff' },
          Button: { fontWeight: 500 },
          Card: { headerFontSize: 14 },
          Menu: { itemBorderRadius: 6 },
        },
      }}
    >
      <AntApp>
        <QueryClientProvider client={queryClient}>
          <RouterProvider router={router} />
        </QueryClientProvider>
      </AntApp>
    </ConfigProvider>
  )
}
