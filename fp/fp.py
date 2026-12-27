#!/usr/bin/env python3

import asyncio
import random
import re
import warnings

import lxml.html as lh
import requests

from fp.errors import FreeProxyException

try:
    import aiohttp
except ImportError:
    # Optional dependency -- install with: pip install "free-proxy[async]"
    aiohttp = None


class FreeProxy:
    '''
    FreeProxy class scrapes proxies from the SSL, US, UK and main lists on
    <https://free-proxy-list.net> and checks if proxy is working.
    There is possibility to filter proxies by country and acceptable timeout.
    You can also randomize list of proxies from where script would get first
    working proxy.
    '''

    # Matched by header name, not position.
    _REQUIRED_COLUMNS = ('ip:port', 'protocol', 'anonymity')

    # The country code is only published as the flag's CSS class, e.g. "flag flag-us".
    _FLAG_CLASS = re.compile(r'(?:^|\s)flag-([a-z]{2})(?=\s|$)')

    # Points the deprecation warning at the caller's line.
    _warning_stacklevel = 2

    def __init__(self, country_id=None, timeout=0.5, rand=False, anonym=False, elite=False, google=None, https=False, url='https://www.google.com', request_timeout=10):
        if google is not None:
            warnings.warn(
                'The google parameter is deprecated and ignored: the proxy list '
                'sites no longer publish this information. It will be removed '
                'in the next major release.',
                DeprecationWarning, stacklevel=self._warning_stacklevel)
        self.country_id = country_id
        self.timeout = timeout
        self.request_timeout = request_timeout
        self.random = rand
        self.anonym = anonym
        self.elite = elite
        self.google = google
        self.schema = 'https' if https else 'http'
        self.url = url

    def get_proxy_list(self, repeat):
        try:
            page = requests.get(self._website(repeat), timeout=self.request_timeout)
        except requests.exceptions.RequestException as e:
            raise FreeProxyException(
                f'Request to {self._website(repeat)} failed') from e
        return self._parse_proxy_list(page.content)

    def _parse_proxy_list(self, content):
        try:
            doc = lh.fromstring(content)
            tr_elements = doc.xpath('//*[@id="list"]//tr')
            if not tr_elements:
                # No table at all (e.g. a maintenance page): let get() fall back.
                return []
            header =[cell.text_content().strip().lower() for cell in tr_elements[0]]
            rows = [dict(zip(header, (cell.text_content().strip() for cell in tr)),
                         code=self._country_code(tr))
                    for tr in tr_elements[1:] if len(tr) == len(header)]
        except Exception as e:
            raise FreeProxyException('Failed to get list of proxies') from e
        missing = [name for name in self._REQUIRED_COLUMNS if name not in header]
        if missing:
            raise FreeProxyException(
                f'Unexpected proxy list layout, missing columns: {", ".join(missing)}')
        if self.country_id and rows and not any(row['code'] for row in rows):
            raise FreeProxyException(
                'Unexpected proxy list layout, country codes not found')
        return [row['ip:port'] for row in rows if self._criteria(row)]

    def _country_code(self, tr):
        for css_class in tr.xpath('.//@class'):
            match = self._FLAG_CLASS.search(css_class)
            if match:
                return match.group(1).upper()
        return None

    def _website(self, repeat):
        if repeat:
            return "https://free-proxy-list.net"
        elif self.country_id == ['US']:
            return 'https://free-proxy-list.net/us-proxy.html'
        elif self.country_id == ['GB']:
            return 'https://free-proxy-list.net/uk-proxy.html'
        else:
            return 'https://free-proxy-list.net/ssl-proxy.html'

    def _criteria(self, row):
        anonymity = row['anonymity'].lower()
        protocol = row['protocol'].lower()
        # "HTTPS" marks HTTP proxies that can also tunnel HTTPS traffic.
        # SOCKS proxies don't work through an http:// proxy URL.
        protocol_criteria = protocol in ('http', 'https')
        country_criteria = not self.country_id or (
            row['code'] is not None and row['code'] in self.country_id)
        elite_criteria = not self.elite or anonymity == 'elite'
        anonym_criteria = not self.anonym or self.elite or anonymity == 'anonymous'
        https_criteria = self.schema == 'http' or protocol == 'https'
        return protocol_criteria and country_criteria and elite_criteria and anonym_criteria and https_criteria

    def get(self, repeat=False):
        '''Returns a working proxy that matches the specified parameters.'''
        proxy_list = self.get_proxy_list(repeat)
        if self.random:
            random.shuffle(proxy_list)
        working_proxy = None
        for proxy_address in proxy_list:
            # requests selects the proxy by the URL scheme, so the mapping
            # must cover both -- otherwise e.g. an https test URL with the
            # default http schema bypasses the proxy entirely.
            proxies = {'http': f'http://{proxy_address}',
                       'https': f'http://{proxy_address}'}
            try:
                working_proxy = self.__check_if_proxy_is_working(proxies)
                if working_proxy:
                    return working_proxy
            except requests.exceptions.RequestException:
                continue
        if not working_proxy and not repeat:
            if self.country_id is not None:
                self.country_id = None
            return self.get(repeat=True)
        raise FreeProxyException(
            'There are no working proxies at this time.')

    def __check_if_proxy_is_working(self, proxies):
        url = self.url
        ip = proxies[self.schema].split(':')[1][2:]
        with requests.get(url, proxies=proxies, timeout=self.timeout, stream=True) as r:
            if r.raw.connection.sock and r.raw.connection.sock.getpeername()[0] == ip:
                return proxies[self.schema]
        return


class AsyncFreeProxy(FreeProxy):
    '''
    Asynchronous variant of FreeProxy built on aiohttp. Requires the "async"
    extra: pip install "free-proxy[async]".

    Public methods mirror FreeProxy but are coroutines: call them with await
    from your own event loop, or via asyncio.run() in a plain script:

        proxy = asyncio.run(AsyncFreeProxy().get())

    Proxies are checked concurrently (up to max_concurrent at a time) and the
    first working one wins; remaining checks are cancelled.
    '''

    # One extra frame: our __init__ calls super().__init__().
    _warning_stacklevel = FreeProxy._warning_stacklevel + 1

    def __init__(self, *args, max_concurrent=20, **kwargs):
        if aiohttp is None:
            raise FreeProxyException(
                'aiohttp is not installed. Install async support with: pip install "free-proxy[async]"')
        if max_concurrent < 1:
            # 0 would park every task on the semaphore forever -- the
            # request timeout never starts while waiting for a slot.
            raise ValueError('max_concurrent must be a positive integer')
        super().__init__(*args, **kwargs)
        self.max_concurrent = max_concurrent

    async def get_proxy_list(self, repeat):
        timeout = aiohttp.ClientTimeout(total=self.request_timeout)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(self._website(repeat)) as response:
                    content = await response.read()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise FreeProxyException(
                f'Request to {self._website(repeat)} failed') from e
        return self._parse_proxy_list(content)

    async def get(self, repeat=False):
        '''Returns a working proxy that matches the specified parameters.'''
        proxy_list = await self.get_proxy_list(repeat)
        if self.random:
            random.shuffle(proxy_list)
        working_proxy = await self._find_working_proxy(proxy_list)
        if working_proxy:
            return working_proxy
        if not repeat:
            if self.country_id is not None:
                self.country_id = None
            return await self.get(repeat=True)
        raise FreeProxyException(
            'There are no working proxies at this time.')

    async def _find_working_proxy(self, proxy_list):
        semaphore = asyncio.Semaphore(self.max_concurrent)
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            tasks = [asyncio.create_task(self._check_if_proxy_is_working(session, semaphore, proxy_address))
                     for proxy_address in proxy_list]
            try:
                for finished in asyncio.as_completed(tasks):
                    working_proxy = await finished
                    if working_proxy:
                        return working_proxy
                return None
            finally:
                # Cancel unfinished checks (no-op for finished tasks) and let
                # the cancellations settle before the session closes under them.
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _check_if_proxy_is_working(self, session, semaphore, proxy_address):
        async with semaphore:
            try:
                async with session.get(self.url, proxy=f'http://{proxy_address}') as response:
                    connection = response.connection
                    if connection is None or connection.transport is None:
                        return None
                    peername = connection.transport.get_extra_info('peername')
                    if peername and peername[0] == proxy_address.split(':')[0]:
                        return f'http://{proxy_address}'
            except Exception:
                # A broken proxy can trigger anything, e.g. AttributeError
                # in aiohttp 3.8.x. CancelledError is not an Exception.
                pass
            return None
