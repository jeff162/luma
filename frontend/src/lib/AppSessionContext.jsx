/* eslint-disable react-refresh/only-export-components -- provider + useAppSession hook live together by design */

// What the shell learned at bootstrap — sign-in mode, the current user or profile, the database instance,
// build and install facts, whether demo data is loaded — shared so a page reads it here rather than
// asking the server again.

import { createContext, useContext } from 'react'

const AppSessionContext = createContext(null)

export function AppSessionProvider({ value, children }) {
  return (
    <AppSessionContext.Provider value={value}>
      {children}
    </AppSessionContext.Provider>
  )
}

export function useAppSession() {
  const context = useContext(AppSessionContext)
  if (!context) {
    throw new Error('useAppSession must be used within an AppSessionProvider.')
  }
  return context
}
