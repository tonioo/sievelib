"""
A MANAGESIEVE client. 

A protocol for securely managing Sieve scripts on a remote server.
This protocol allows a user to have multiple scripts, and also alerts
a user to syntactically flawed scripts.

Implementation based on RFC 5804.
"""

import base64
from functools import wraps
import re
import socket
import ssl as ssllib
import warnings
from typing import Any, List, Optional, Tuple

from . import tools


CRLF = b"\r\n"

KNOWN_CAPABILITIES = [
    "IMPLEMENTATION",
    "SASL",
    "SIEVE",
    "STARTTLS",
    "NOTIFY",
    "LANGUAGE",
    "VERSION",
]

SUPPORTED_AUTH_MECHS = ["PLAIN", "LOGIN", "OAUTHBEARER", "XOAUTH2"]


class Error(Exception):
    pass


class Response(Exception):
    def __init__(self, code: bytes, data: bytes):
        self.code = code
        self.data = data

    def __str__(self):
        return "%s %s" % (self.code, self.data)


class Literal(Exception):
    def __init__(self, value):
        self.value = value

    def __str__(self):
        return "{%d}" % self.value


def authentication_required(meth):
    """Simple class method decorator.

    Checks if the client is currently connected.

    :param meth: the original called method
    """

    @wraps(meth)
    def check(cls, *args, **kwargs):
        if cls.authenticated:
            return meth(cls, *args, **kwargs)
        raise Error("Authentication required")

    return check


class Client:
    read_size = 4096
    read_timeout = 5

    def __init__(
        self,
        srvaddr: str,
        srvport: int = 4190,
        srvhostname: Optional[str] = None,
        debug: bool = False,
        timeout: Optional[float] = None,
    ):
        # Set before any check: __del__ reads it, even when __init__ raises
        self.sock: socket.socket = None
        if timeout is not None and timeout <= 0:
            raise ValueError("Non-blocking socket (timeout<=0) is not supported")
        self.timeout = timeout
        self.srvaddr = srvaddr
        self.srvport = srvport
        self.__debug = debug
        self.__read_buffer: bytes = b""
        self.authenticated: bool = False
        self.errcode: bytes = None
        self.errmsg: bytes = b""
        self.srvhostname = srvhostname if srvhostname else self.srvaddr

        self.__capabilities: dict[str, str] = {}
        self.__respcode_expr = re.compile(rb"(OK|NO|BYE)\s*(.+)?")
        # [ "(" resp-code ")" ] [ quoted / literal ], see RFC 5804, section 4
        self.__error_expr = re.compile(
            rb'(?:\((?P<code>(?:[^)"]|"(?:[^"\\]|\\.)*")*)\)\s*)?'
            rb'(?:"(?P<quoted>(?:[^"\\]|\\.)*)"|\{(?P<size>\d+)\+?\})?$'
        )
        self.__size_expr = re.compile(rb"\{(\d+)\+?\}")
        self.__literal_expr = re.compile(rb"\{(\d+)\+?\}\r\n")
        self.__active_expr = re.compile(rb"ACTIVE", re.IGNORECASE)

    def __del__(self):
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def __dprint(self, message):
        if not self.__debug:
            return
        print("DEBUG: %s" % message)

    def __read_block(self, size: int) -> bytes:
        """Read a block of 'size' bytes from the server.

        An internal buffer is used to read data from the server. If
        enough data is available from it, we return that data.

        Eventually, we try to grab the missing part from the server
        for ``timeout`` (or ``read_timeout``) seconds. If no data can be
        retrieved, or if the connection is closed before the whole
        block is received, it is considered as a fatal error and an
        'Error' exception is raised.

        :param size: number of bytes to read
        :rtype: string
        :returns: the read block
        """
        buf = b""
        if len(self.__read_buffer):
            limit = size if size <= len(self.__read_buffer) else len(self.__read_buffer)
            buf = self.__read_buffer[:limit]
            self.__read_buffer = self.__read_buffer[limit:]
            size -= limit
        while size:
            try:
                nval = self.sock.recv(size)
            except (socket.timeout, ssllib.SSLError):
                raise Error("Failed to read %d bytes from the server" % size)
            self.__dprint(nval)
            if not len(nval):
                raise Error("Connection closed by server")
            buf += nval
            size -= len(nval)
        return buf

    def __read_line(self) -> bytes:
        """Read one line from the server.

        An internal buffer is used to read data from the server
        (blocks of Client.read_size bytes). If the buffer
        is not empty, we try to find an entire line to return.

        If we failed, we try to read new content from the server for
        ``timeout`` (or ``read_timeout``) seconds. If no data can be
        retrieved, or if the connection is closed, it is considered
        as a fatal error and an 'Error' exception is raised.

        :rtype: string
        :return: the read line
        """
        ret = b""
        while True:
            try:
                pos = self.__read_buffer.index(CRLF)
                ret = self.__read_buffer[:pos]
                self.__read_buffer = self.__read_buffer[pos + len(CRLF) :]
                break
            except ValueError:
                pass
            try:
                nval = self.sock.recv(self.read_size)
                self.__dprint(nval)
                if not len(nval):
                    raise Error("Connection closed by server")
                self.__read_buffer += nval
            except (socket.timeout, ssllib.SSLError):
                raise Error("Failed to read data from the server")

        if len(ret):
            m = self.__size_expr.match(ret)
            if m:
                raise Literal(int(m.group(1)))

            m = self.__respcode_expr.match(ret)
            if m:
                if m.group(1) == b"BYE":
                    raise Error("Connection closed by server")
                if m.group(1) == b"NO":
                    self.__parse_error(m.group(2))
                raise Response(m.group(1), m.group(2))
        return ret

    def __read_response(self, nblines: int = -1) -> Tuple[bytes, bytes, bytes]:
        """Read a response from the server.

        In the usual case, we read lines until we find one that looks
        like a response (OK|NO|BYE\\s*(.+)?).

        If *nblines* > 0, we read excactly nblines before returning.

        :param nblines: number of lines to read (default : -1)
        :rtype: tuple
        :return: a tuple of the form (code, data, response). If
        nblines is provided, code and data can be equal to None.
        """
        resp, code, data = (b"", None, None)
        cpt = 0
        while True:
            try:
                line = self.__read_line()
            except Response as inst:
                code = inst.code
                data = inst.data
                break
            except Literal as inst:
                resp += self.__read_block(inst.value)
                if not resp.endswith(CRLF):
                    resp += self.__read_line() + CRLF
                continue
            if not len(line):
                continue
            resp += line + CRLF
            cpt += 1
            if nblines != -1 and cpt == nblines:
                break

        return (code, data, resp)

    def __prepare_args(self, args: List[Any]) -> List[bytes]:
        """Format command arguments before sending them.

        Command arguments of type string must be quoted, the only
        exception concerns literals (as built by __prepare_content).

        :param args: list of arguments
        :return: a list for transformed arguments
        """
        ret = []
        for a in args:
            if isinstance(a, bytes):
                m = self.__literal_expr.match(a)
                if m and len(a) - m.end() == int(m.group(1)):
                    # complete literal: self-delimited, sent as is
                    ret += [a]
                    continue
                if re.search(rb"[\r\n\0]", a):
                    raise Error("Invalid character in argument: %r" % a)
                ret += [tools.quote(a.decode("utf-8")).encode("utf-8")]
                continue
            ret += [bytes(str(a).encode("utf-8"))]
        return ret

    def __prepare_content(self, content: str) -> bytes:
        """Format script content before sending it.

        Line breaks are normalized to CRLF, as required by RFC 5228,
        then script length must be inserted before the content,
        enclosed in curly braces, separated by CRLF.

        :param content: script content as str or bytes
        :return: transformed script as bytes
        """
        bcontent: bytes = re.sub(r"\r?\n", "\r\n", content).encode("utf-8")
        return b"{%d+}%s%s" % (len(bcontent), CRLF, bcontent)

    def __send_command(
        self,
        name: str,
        args: Optional[List[bytes]] = None,
        withcontent: bool = False,
        extralines: Optional[List[bytes]] = None,
        nblines: int = -1,
    ) -> Tuple[str, str, bytes]:
        """Send a command to the server.

        If args is not empty, we concatenate the given command with
        the content of this list. If extralines is not empty, they are
        sent one by one to the server. (CLRF are automatically
        appended to them)

        We wait for a response just after the command has been sent.

        :param name: the command to sent
        :param args: a list of arguments for this command
        :param withcontent: tells the function to return the server's response
                            or not
        :param extralines: a list of extra lines to sent after the command
        :param nblines: the number of response lines to read (all by default)

        :returns: a tuple of the form (code, data[, response])

        """
        tosend = name.encode("utf-8")
        if args:
            tosend += b" " + b" ".join(self.__prepare_args(args))
        self.__dprint(b"Command: " + tosend)
        try:
            self.sock.sendall(tosend + CRLF)
            if extralines:
                for l in extralines:
                    self.sock.sendall(l + CRLF)
        except OSError as e:
            raise Error("Failed to send data to the server: %s" % str(e))
        code, data, content = self.__read_response(nblines)

        if isinstance(code, bytes):
            code = code.decode("utf-8")
        if isinstance(data, bytes):
            data = data.decode("utf-8")

        if withcontent:
            return (code, data, content)
        return (code, data)

    def __get_capabilities(self) -> bool:
        code, data, capabilities = self.__read_response()
        if code == b"NO":
            return False

        for l in capabilities.splitlines():
            parts = l.split(None, 1)
            cname = parts[0].strip(b'"').decode("utf-8")
            if cname not in KNOWN_CAPABILITIES:
                continue
            self.__capabilities[cname] = (
                parts[1].strip(b'"').decode("utf-8") if len(parts) > 1 else None
            )
        return True

    def __parse_error(self, text: Optional[bytes]):
        """Parse an error received from the server.

        The error may contain a response code, between parentheses,
        and a message, given as a quoted string or as a literal. In
        the latter case, we grab the remaining content from the
        server.

        On succes, the two public members errcode and errmsg are
        filled with the parsing results.

        :param text: the response to parse
        """
        self.errcode = b""
        self.errmsg = b""
        m = self.__error_expr.match(text or b"")
        if m is None:
            raise Error("Bad error message")
        if m.group("code") is not None:
            self.errcode = m.group("code")
        if m.group("quoted") is not None:
            self.errmsg = re.sub(rb"\\(.)", rb"\1", m.group("quoted"))
        elif m.group("size") is not None:
            # the literal is followed by the CRLF ending the response
            self.errmsg = self.__read_block(int(m.group("size")) + 2)[:-2]

    def _plain_authentication(
        self, login: bytes, password: bytes, authz_id: bytes = b""
    ) -> bool:
        """SASL PLAIN authentication

        :param login: username
        :param password: clear password
        :return: True on success, False otherwise.
        """
        params = base64.b64encode(b"\0".join([authz_id, login, password]))
        code, data = self.__send_command("AUTHENTICATE", [b"PLAIN", params])
        if code == "OK":
            return True
        return False

    def _login_authentication(
        self, login: bytes, password: bytes, authz_id: bytes = b""
    ) -> bool:
        """SASL LOGIN authentication

        :param login: username
        :param password: clear password
        :return: True on success, False otherwise.
        """
        extralines = [
            b'"%s"' % base64.b64encode(login),
            b'"%s"' % base64.b64encode(password),
        ]
        code, data = self.__send_command(
            "AUTHENTICATE", [b"LOGIN"], extralines=extralines
        )
        if code == "OK":
            return True
        return False

    def _oauthbearer_authentication(
        self, login: bytes, password: bytes, authz_id: bytes = b""
    ) -> bool:
        """
        OAUTHBEARER authentication.

        :param login: username
        :param password: clear password
        :return: True on success, False otherwise.
        """
        token = b"n,a=" + login + b",\001auth=Bearer " + password + b"\001\001"
        token = base64.b64encode(token)
        code, data = self.__send_command("AUTHENTICATE", [b"OAUTHBEARER", token])
        if code == "OK":
            return True
        return False

    def _xoauth2_authentication(
        self, login: bytes, password: bytes, authz_id: bytes = b""
    ) -> bool:
        """
        OAUTHBEARER authentication.

        :param login: username
        :param password: access token
        :return: True on success, False otherwise.
        """
        token = b"user=" + login + b",\001auth=Bearer " + password + b"\001\001"
        token = base64.b64encode(token)
        code, data = self.__send_command("AUTHENTICATE", [b"XOAUTH2", token])
        if code == "OK":
            return True
        return False

    def __authenticate(
        self,
        login: str,
        password: str,
        authz_id: str = "",
        authmech: Optional[str] = None,
    ) -> bool:
        """AUTHENTICATE command

        Actually, it is just a wrapper to the real commands (one by
        mechanism). We try all supported mechanisms (from the
        strongest to the weakest) until we find one supported by the
        server.

        Then we try to authenticate (only once).

        :param login: username
        :param password: clear password
        :param authz_id: authorization ID
        :param authmech: prefered authentication mechanism
        :return: True on success, False otherwise
        """
        if "SASL" not in self.__capabilities:
            raise Error("SASL not supported by the server")
        srv_mechanisms = self.get_sasl_mechanisms()

        if authmech is None:
            mech_list = SUPPORTED_AUTH_MECHS
        else:
            mech_list = [authmech]

        for mech in mech_list:
            if mech not in srv_mechanisms:
                continue
            mech = mech.lower().replace("-", "_")
            auth_method = getattr(self, "_%s_authentication" % mech)
            if auth_method(
                login.encode("utf-8"),
                password.encode("utf-8"),
                authz_id.encode("utf-8"),
            ):
                self.authenticated = True
                return True
            return False

        self.errmsg = b"No suitable mechanism found"
        return False

    def __enable_ssl(
        self, keyfile: Optional[str] = None, certfile: Optional[str] = None
    ):
        """Enable encryption for current socket.

        The wrapped socket keeps the timeout of the plain socket. A
        timeout during the handshake is reported as an 'Error'.
        """
        context = ssllib.create_default_context()
        if certfile is not None:
            context.load_cert_chain(certfile, keyfile=keyfile)
        try:
            nsock = context.wrap_socket(self.sock, server_hostname=self.srvhostname)
        except ssllib.SSLError as e:
            raise Error("SSL error: %s" % str(e))
        except OSError as e:
            raise Error("SSL handshake failed: %s" % str(e))
        self.sock = nsock

    def __starttls(self, **kwargs) -> bool:
        """STARTTLS command

        See MANAGESIEVE specifications, section 2.2.

        :param keyfile: an eventual private key to use
        :param certfile: an eventual certificate to use
        :rtype: boolean
        """
        if not self.has_tls_support():
            raise Error("STARTTLS not supported by the server")
        code, data = self.__send_command("STARTTLS")
        if code != "OK":
            return False
        self.__enable_ssl(**kwargs)
        self.__capabilities = {}
        self.__get_capabilities()
        return True

    def get_implementation(self) -> str:
        """Returns the IMPLEMENTATION value.

        It is read from server capabilities. (see the CAPABILITY
        command)

        :rtype: string
        """
        return self.__capabilities["IMPLEMENTATION"]

    def get_sasl_mechanisms(self) -> List[str]:
        """Returns the supported authentication mechanisms.

        They're read from server capabilities. (see the CAPABILITY
        command)

        :rtype: list of string
        """
        return self.__capabilities["SASL"].split()

    def has_tls_support(self) -> bool:
        """Tells if the server has STARTTLS support or not.

        It is read from server capabilities. (see the CAPABILITY
        command)

        :rtype: boolean
        """
        return "STARTTLS" in self.__capabilities

    def get_sieve_capabilities(self):
        """Returns the SIEVE extensions supported by the server.

        They're read from server capabilities. (see the CAPABILITY
        command)

        :rtype: string
        """
        if isinstance(self.__capabilities["SIEVE"], str):
            self.__capabilities["SIEVE"] = self.__capabilities["SIEVE"].split()
        return self.__capabilities["SIEVE"]

    def connect(
        self,
        login: str,
        password: str,
        authz_id: str = "",
        starttls: bool = False,
        ssl: bool = False,
        authmech: Optional[str] = None,
    ):
        """Establish a connection with the server.

        This function must be used. It read the server capabilities
        and wraps calls to STARTTLS and AUTHENTICATE commands.

        :param login: username
        :param password: clear password
        :param starttls: use a TLS connection or not
        :param ssl: use implict TLS/SSL when connecting
        :param authmech: prefered authenticate mechanism
        :rtype: boolean

        The connection uses the ``timeout`` given to the constructor
        (socket default if None). Reads and writes then use ``timeout``,
        or ``read_timeout`` if no timeout was given.
        """
        if authmech is not None and authmech not in SUPPORTED_AUTH_MECHS:
            raise Error("Unsupported authentication mechanism: %s" % authmech)
        try:
            if self.timeout is not None:
                self.sock = socket.create_connection(
                    (self.srvaddr, self.srvport), self.timeout
                )
            else:
                self.sock = socket.create_connection((self.srvaddr, self.srvport))
            self.sock.settimeout(
                self.timeout if self.timeout is not None else self.read_timeout
            )
        except socket.error as msg:
            raise Error("Connection to server failed: %s" % str(msg))

        if ssl:
            self.__enable_ssl()

        if not self.__get_capabilities():
            raise Error("Failed to read capabilities from server")
        if not ssl and starttls and not self.__starttls():
            return False
        if not isinstance(self.sock, ssllib.SSLSocket):
            warnings.warn(
                "Credentials are sent over an unencrypted connection, "
                "use starttls=True or ssl=True",
                stacklevel=2,
            )
        if self.__authenticate(login, password, authz_id, authmech):
            return True
        return False

    def logout(self):
        """Disconnect from the server

        See MANAGESIEVE specifications, section 2.3
        """
        self.__send_command("LOGOUT")

    def capability(self):
        """Ask server capabilities.

        See MANAGESIEVE specifications, section 2.4 This command does
        not affect capabilities recorded by this client.

        :rtype: string
        """
        code, data, capabilities = self.__send_command("CAPABILITY", withcontent=True)
        if code == "OK":
            return capabilities
        return None

    @authentication_required
    def havespace(self, scriptname: str, scriptsize: int) -> bool:
        """Ask for available space.

        See MANAGESIEVE specifications, section 2.5

        :param scriptname: script's name
        :param scriptsize: script's size
        :rtype: boolean
        """
        code, data = self.__send_command(
            "HAVESPACE", [scriptname.encode("utf-8"), scriptsize]
        )
        if code == "OK":
            return True
        return False

    @authentication_required
    def listscripts(self) -> Tuple[str, List[str]]:
        """List available scripts.

        See MANAGESIEVE specifications, section 2.7

        :returns: a 2-uple (active script, [script1, ...])
        """
        code, data, listing = self.__send_command("LISTSCRIPTS", withcontent=True)
        if code == "NO":
            return None
        ret: List[str] = []
        active_script: str = None
        for l in listing.splitlines():
            if self.__size_expr.match(l):
                continue
            m = re.match(rb'"([^"]+)"\s*(.+)', l)
            if m is None:
                ret += [l.strip(b'"').decode("utf-8")]
                continue
            script = m.group(1).decode("utf-8")
            if self.__active_expr.match(m.group(2)):
                active_script = script
                continue
            ret += [script]
        self.__dprint(ret)
        return (active_script, ret)

    @authentication_required
    def getscript(self, name: str) -> str:
        """
        Download a script from the server.

        See MANAGESIEVE specifications, section 2.9

        :param name: script's name
        :rtype: string
        :returns: the script's content on succes, None otherwise
        """
        code, data, content = self.__send_command(
            "GETSCRIPT", [name.encode("utf-8")], withcontent=True
        )
        if code == "OK":
            lines = content.splitlines()
            if self.__size_expr.match(lines[0]) is not None:
                lines = lines[1:]
            return "\n".join([line.decode("utf-8") for line in lines])
        return None

    @authentication_required
    def putscript(self, name: str, content: str) -> bool:
        """Upload a script to the server

        See MANAGESIEVE specifications, section 2.6

        :param name: script's name
        :param content: script's content
        :rtype: boolean
        """
        bcontent = self.__prepare_content(content)
        code, data = self.__send_command("PUTSCRIPT", [name.encode("utf-8"), bcontent])
        if code == "OK":
            return True
        return False

    @authentication_required
    def deletescript(self, name: str) -> bool:
        """Delete a script from the server

        See MANAGESIEVE specifications, section 2.10

        :param name: script's name
        :rtype: boolean
        """
        code, data = self.__send_command("DELETESCRIPT", [name.encode("utf-8")])
        if code == "OK":
            return True
        return False

    @authentication_required
    def renamescript(self, oldname: str, newname: str) -> bool:
        """Rename a script on the server

        See MANAGESIEVE specifications, section 2.11.1

        As this command is optional, we emulate it if the server does
        not support it.

        :param oldname: current script's name
        :param newname: new script's name
        :rtype: boolean
        """
        if "VERSION" in self.__capabilities:
            code, data = self.__send_command(
                "RENAMESCRIPT", [oldname.encode("utf-8"), newname.encode("utf-8")]
            )
            if code == "OK":
                return True
            return False

        listing = self.listscripts()
        if listing is None:
            return False
        active_script, scripts = listing
        if oldname != active_script and oldname not in scripts:
            self.errmsg = b"Old script does not exist"
            return False
        if newname in scripts:
            self.errmsg = b"New script already exists"
            return False
        oldscript = self.getscript(oldname)
        if oldscript is None:
            return False
        if not self.putscript(newname, oldscript):
            return False
        if active_script == oldname:
            if not self.setactive(newname):
                return False
        if not self.deletescript(oldname):
            return False
        return True

    @authentication_required
    def setactive(self, scriptname: str) -> bool:
        """Define the active script

        See MANAGESIEVE specifications, section 2.8

        If scriptname is empty, the current active script is disabled,
        ie. there will be no active script anymore.

        :param scriptname: script's name
        :rtype: boolean
        """
        code, data = self.__send_command("SETACTIVE", [scriptname.encode("utf-8")])
        if code == "OK":
            return True
        return False

    @authentication_required
    def checkscript(self, content: str) -> bool:
        """Check whether a script is valid

        See MANAGESIEVE specifications, section 2.12

        :param name: script's content
        :rtype: boolean
        """
        if "VERSION" not in self.__capabilities:
            raise NotImplementedError("server does not support CHECKSCRIPT command")
        bcontent = self.__prepare_content(content)
        code, data = self.__send_command("CHECKSCRIPT", [bcontent])
        if code == "OK":
            return True
        return False
