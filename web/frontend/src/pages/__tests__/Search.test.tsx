import { describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { Link, MemoryRouter, Route, Routes, useLocation } from 'react-router'

const { apiPost } = vi.hoisted(() => ({ apiPost: vi.fn(async () => []) }))

vi.mock('../../api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../api/client')>()),
  api: { post: apiPost },
}))

import { ApiError } from '../../api/client'
import { Search } from '../Search'

function Address() {
  const { pathname, search } = useLocation()
  return <output>{pathname + search}</output>
}

describe('Search', () => {
  it('renders the spec page title', () => {
    render(
      <MemoryRouter>
        <Search />
      </MemoryRouter>,
    )
    expect(
      screen.getByRole('heading', { name: /search the archive/i }),
    ).toBeInTheDocument()
  })

  it('shows the empty-state prompt when there is no query', () => {
    render(
      <MemoryRouter>
        <Search />
      </MemoryRouter>,
    )
    expect(screen.getByText(/try a phrase/i)).toBeInTheDocument()
    expect(screen.getByText(/search by feeling/i)).toBeInTheDocument()
  })

  it('searches typed text without putting it in a URL', async () => {
    render(
      <MemoryRouter initialEntries={['/app/search']}>
        <Search />
        <Address />
      </MemoryRouter>,
    )
    fireEvent.change(screen.getByPlaceholderText(/what are you looking for/i), {
      target: { value: 'zzz' },
    })
    await waitFor(() =>
      expect(screen.getByText(/nothing found for "zzz"/i)).toBeInTheDocument(),
    )
    expect(apiPost).toHaveBeenLastCalledWith('/search', { q: 'zzz' })
    expect(screen.getByRole('status')).toHaveTextContent(/^\/app\/search$/)
  })

  it('explains a rate limit until the next search succeeds', async () => {
    apiPost.mockRejectedValueOnce(new ApiError(429, 'raw body'))
    render(
      <MemoryRouter initialEntries={['/app/search']}>
        <Search />
      </MemoryRouter>,
    )
    const input = screen.getByPlaceholderText(/what are you looking for/i)
    fireEvent.change(input, { target: { value: 'first' } })
    expect(await screen.findByText(/too many searches/i)).toBeInTheDocument()
    expect(screen.queryByText(/searching…/i)).not.toBeInTheDocument()

    fireEvent.change(input, { target: { value: 'second' } })
    expect(await screen.findByText(/nothing found for "second"/i)).toBeInTheDocument()
    expect(screen.queryByText(/too many searches/i)).not.toBeInTheDocument()
  })

  it('ignores a failure that arrives after the query changed', async () => {
    let failFirst = (_: Error) => {}
    apiPost.mockImplementationOnce(
      () => new Promise((_, reject) => { failFirst = reject }),
    )
    render(
      <MemoryRouter initialEntries={['/app/search']}>
        <Search />
      </MemoryRouter>,
    )
    const input = screen.getByPlaceholderText(/what are you looking for/i)
    fireEvent.change(input, { target: { value: 'first' } })
    expect(await screen.findByText(/searching…/i)).toBeInTheDocument()
    fireEvent.change(input, { target: { value: 'second' } })
    expect(await screen.findByText(/nothing found for "second"/i)).toBeInTheDocument()

    await act(async () => failFirst(new ApiError(429, 'raw body')))
    expect(screen.queryByText(/too many searches/i)).not.toBeInTheDocument()
  })

  it('runs an old ?q= link and removes the text from the address', async () => {
    render(
      <MemoryRouter initialEntries={['/app/search?q=zzz']}>
        <Search />
        <Address />
      </MemoryRouter>,
    )
    await waitFor(() =>
      expect(screen.getByText(/nothing found for "zzz"/i)).toBeInTheDocument(),
    )
    expect(screen.getByRole('status')).toHaveTextContent(/^\/app\/search$/)
  })

  it('does not pull the user back when they leave before the search starts', async () => {
    render(
      <MemoryRouter initialEntries={['/app/search']}>
        <Routes>
          <Route path="/app/search" element={<Search />} />
          <Route path="/app" element={<p>Home</p>} />
        </Routes>
        <Link to="/app">Leave</Link>
        <Address />
      </MemoryRouter>,
    )
    fireEvent.change(screen.getByPlaceholderText(/what are you looking for/i), {
      target: { value: 'zzz' },
    })
    fireEvent.click(screen.getByRole('link', { name: 'Leave' }))
    await new Promise((resolve) => setTimeout(resolve, 400))
    expect(screen.getByRole('status')).toHaveTextContent(/^\/app$/)
  })
})
