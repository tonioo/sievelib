"""
SIEVE commands representation

This module contains classes that represent known commands. They all
inherit from the Command class which provides generic method for
command manipulation or parsing.

There are three command types (each one represented by a class):
 * control (ControlCommand) : Control structures are needed to allow
   for multiple and conditional actions
 * action (ActionCommand) : Actions that can be applied on emails
 * test (TestCommand) : Tests are used in conditionals to decide which
   part(s) of the conditional to execute

Finally, each known command is represented by its own class which
provides extra information such as:
 * expected arguments,
 * completion callback,
 * etc.

"""

from collections.abc import Iterable
import sys
import threading
from typing import Any, Dict, Iterator, List, Optional, TypedDict, Union
from typing_extensions import NotRequired

from . import tools


class CommandError(Exception):
    """Base command exception class."""


class UnknownCommand(CommandError):
    """Specific exception raised when an unknown command is encountered"""

    def __init__(self, name: str):
        self.name = name

    def __str__(self):
        return "unknown command '%s'" % self.name


class BadArgument(CommandError):
    """Specific exception raised when a bad argument is encountered"""

    def __init__(self, command, seen, expected):
        self.command = command
        self.seen = seen
        self.expected = expected

    def __str__(self):
        return "bad argument %s for command %s (%s expected)" % (
            self.seen,
            self.command,
            self.expected,
        )


class BadValue(CommandError):
    """Specific exception raised when a bad argument value is encountered"""

    def __init__(self, argument, value):
        self.argument = argument
        self.value = value

    def __str__(self):
        return "bad value %s for argument %s" % (self.value, self.argument)


class ExtensionNotLoaded(CommandError):
    """Raised when an extension is not loaded."""

    def __init__(self, name):
        self.name = name

    def __str__(self):
        return "extension '{}' not loaded".format(self.name)


class CommandExtraArg(TypedDict):
    """Type definition for command extra argument."""

    type: Union[str, List[str]]
    values: NotRequired[List[str]]
    valid_for: NotRequired[List[str]]
    required: NotRequired[bool]
    extension_values: NotRequired[Dict[str, str]]


class CommandArg(TypedDict):
    """Type definition for command argument."""

    name: str
    type: List[str]
    required: NotRequired[bool]
    values: NotRequired[List[str]]
    extra_arg: NotRequired[CommandExtraArg]
    extension: NotRequired[str]
    extension_values: NotRequired[Dict[str, str]]


# Statement elements (see RFC, section 8.3)
# They are used in different commands.
comparator: CommandArg = {
    "name": "comparator",
    "type": ["tag"],
    "values": [":comparator"],
    "extra_arg": {
        "type": "string",
        "values": ['"i;octet"', '"i;ascii-casemap"'],
        "extension_values": {
            '"i;ascii-numeric"': "comparator-i;ascii-numeric",
            '"i;unicode-casemap"': "comparator-i;unicode-casemap",
        },
    },
    "required": False,
}
address_part: CommandArg = {
    "name": "address-part",
    "values": [":localpart", ":domain", ":all"],
    "type": ["tag"],
    "required": False,
}
match_type: CommandArg = {
    "name": "match-type",
    "values": [":is", ":contains", ":matches"],
    "extension_values": {
        ":count": "relational",
        ":value": "relational",
        ":regex": "regex",
    },
    "extra_arg": {
        "type": "string",
        "values": ['"gt"', '"ge"', '"lt"', '"le"', '"eq"', '"ne"'],
        "valid_for": [":count", ":value"],
    },
    "type": ["tag"],
    "required": False,
}


class _ParserState(threading.local):
    """Parsing state, kept per thread so parsers can run concurrently."""

    def __init__(self):
        # extensions loaded by "require" in the script being parsed
        self.loaded_extensions: List[str] = []


parser_state = _ParserState()


class Command:
    """Generic command representation.

    A command is described as follow:
     * A name
     * A type
     * A description of supported arguments
     * Does it accept an unknown quantity of arguments? (ex: anyof, allof)
     * Does it accept children? (ie. subcommands)
     * Is it an extension?
     * Must follow only certain commands

    """

    args_definition: List[CommandArg]
    _type: str
    variable_args_nb: bool = False
    non_deterministic_args: bool = False
    accept_children: bool = False
    must_follow: Optional[List[str]] = None
    extension: Optional[str] = None

    def __init__(self, parent: Optional["Command"] = None):
        self.parent = parent
        self.arguments: Dict[str, Any] = {}
        self.extra_arguments: Dict[str, Any] = {}  # to store tag arguments
        self.children: List[Command] = []

        self.nextargpos = 0
        self.required_args = -1
        self.rargs_cnt = 0
        self.curarg: Union[CommandArg, None] = (
            None  # for arguments that expect an argument :p (ex: :comparator)
        )

        self.name: str = self.__class__.__name__.replace("Command", "")
        self.name = self.name.lower()

        self.hash_comments: List[bytes] = []

    def __repr__(self):
        return "%s (type: %s)" % (self.name, self._type)

    def tosieve(self, indentlevel: int = 0, target=sys.stdout):
        """Generate the sieve syntax corresponding to this command

        Recursive method.

        :param indentlevel: current indentation level
        :param target: opened file pointer where the content will be printed
        """
        self.__print(self.name, indentlevel, nocr=True, target=target)
        if self.has_arguments():
            for arg in self.args_definition:
                if not arg["name"] in self.arguments:
                    continue
                target.write(" ")
                value = self.arguments[arg["name"]]
                atype = arg["type"]
                if "tag" in atype:
                    target.write(value)
                    if arg["name"] in self.extra_arguments:
                        value = self.extra_arguments[arg["name"]]
                        atype = arg["extra_arg"]["type"]
                        target.write(" ")
                    else:
                        continue

                if type(value) == list:
                    if self.__get_arg_type(arg["name"]) == ["testlist"]:
                        target.write("(")
                        for t in value:
                            t.tosieve(target=target)
                            if value.index(t) != len(value) - 1:
                                target.write(", ")
                        target.write(")")
                    else:
                        target.write(
                            "[{}]".format(
                                ", ".join(
                                    [
                                        v if tools.is_quoted(v) else tools.quote(v)
                                        for v in value
                                    ]
                                )
                            )
                        )
                    continue
                if isinstance(value, Command):
                    # a test is written inline, never indented
                    value.tosieve(target=target)
                    continue

                if "string" in atype:
                    target.write(value)
                    if not value.startswith('"'):  # multi-line string
                        target.write("\n")
                else:
                    target.write(str(value))

        if not self.accept_children:
            if self.get_type() != "test":
                target.write(";\n")
            return
        if self.get_type() != "control":
            return
        target.write(" {\n")
        for ch in self.children:
            ch.tosieve(indentlevel + 4, target=target)
        self.__print("}", indentlevel, target=target)

    def __print(
        self, data: str, indentlevel: int, nocr: bool = False, target=sys.stdout
    ):
        text = "%s%s" % (" " * indentlevel, data)
        if nocr:
            target.write(text)
        else:
            target.write(text + "\n")

    def __get_arg_type(self, arg: str) -> Optional[List[str]]:
        """Return the type corresponding to the given name.

        :param arg: a defined argument name
        """
        for a in self.args_definition:
            if a["name"] == arg:
                return a["type"]
        return None

    def complete_cb(self):
        """Completion callback

        Called when a command is considered as complete by the parser.
        """
        pass

    def get_expected_first(self) -> Optional[List[str]]:
        """Return the first expected token for this command"""
        return None

    def has_arguments(self) -> bool:
        return len(self.args_definition) != 0

    def reassign_arguments(self):
        """Reassign arguments to proper slots.

        Should be called when parsing of commands with non
        deterministic arguments is considered done.
        """
        raise NotImplementedError

    def dump(self, indentlevel: int = 0, target=sys.stdout):
        """Display the command

        Pretty printing of this command and its eventual arguments and
        children. (recursively)

        :param indentlevel: integer that indicates indentation level to apply
        """
        self.__print(self, indentlevel, target=target)
        indentlevel += 4
        if self.has_arguments():
            for arg in self.args_definition:
                if not arg["name"] in self.arguments:
                    continue
                value = self.arguments[arg["name"]]
                atype = arg["type"]
                if "tag" in atype:
                    self.__print(str(value), indentlevel, target=target)
                    if arg["name"] in self.extra_arguments:
                        value = self.extra_arguments[arg["name"]]
                        atype = arg["extra_arg"]["type"]
                    else:
                        continue
                if isinstance(value, list):
                    if self.__get_arg_type(arg["name"]) == ["testlist"]:
                        for t in value:
                            t.dump(indentlevel, target)
                    else:
                        self.__print(
                            "[" + (",".join(value)) + "]", indentlevel, target=target
                        )
                    continue
                if isinstance(value, Command):
                    value.dump(indentlevel, target)
                    continue
                self.__print(str(value), indentlevel, target=target)
        for ch in self.children:
            ch.dump(indentlevel, target)

    def walk(self) -> Iterator["Command"]:
        """Walk through commands."""
        yield self
        if self.has_arguments():
            for arg in self.args_definition:
                if not arg["name"] in self.arguments:
                    continue
                value = self.arguments[arg["name"]]
                if isinstance(value, list):
                    if self.__get_arg_type(arg["name"]) == ["testlist"]:
                        for t in value:
                            for node in t.walk():
                                yield node
                if isinstance(value, Command):
                    for node in value.walk():
                        yield node
        for ch in self.children:
            for node in ch.walk():
                yield node

    def addchild(self, child: "Command") -> bool:
        """Add a new child to the command

        A child corresponds to a command located into a block (this
        command's block). It can be either an action or a control.

        :param child: the new child
        :return: True on succes, False otherwise
        """
        if not self.accept_children:
            return False
        self.children += [child]
        return True

    def iscomplete(
        self, atype: Optional[str] = None, avalue: Optional[str] = None
    ) -> bool:
        """Check if the command is complete

        Check if all required arguments have been encountered. For
        commands that allow an undefined number of arguments, this
        method always returns False.

        :return: True if command is complete, False otherwise
        """
        if self.variable_args_nb:
            return False
        if self.required_args == -1:
            self.required_args = 0
            for arg in self.args_definition:
                if arg.get("required", False):
                    self.required_args += 1
        return (
            self.curarg is None
            or "extra_arg" not in self.curarg
            or (
                "valid_for" in self.curarg["extra_arg"]
                and atype
                and atype in self.curarg["extra_arg"]["type"]
                and avalue not in self.curarg["extra_arg"]["valid_for"]
            )
        ) and (self.rargs_cnt == self.required_args)

    def get_type(self) -> str:
        """Return the command's type"""
        if self._type is None:
            raise NotImplementedError
        return self._type

    def __is_valid_value_for_arg(
        self,
        arg: Union[CommandArg, CommandExtraArg],
        value: str,
        check_extension: bool = True,
    ) -> bool:
        """Check if value is allowed for arg

        Some commands only allow a limited set of values. The method
        always returns True for methods that do not provide such a
        set.

        :param arg: the argument
        :param value: the value to check
        :param check_extension: check if value requires an extension
        :return: True on succes, False otherwise
        """
        if "values" not in arg and "extension_values" not in arg:
            return True
        if "values" in arg and value in arg["values"]:
            return True
        if not isinstance(value, str):
            return False
        if "values" in arg and value.lower() in arg["values"]:
            return True
        if "extension_values" in arg:
            extension = arg["extension_values"].get(value.lower())
            if extension:
                condition = (
                    check_extension and extension not in parser_state.loaded_extensions
                )
                if condition:
                    raise ExtensionNotLoaded(extension)
                return True
        return False

    def __is_valid_type(self, typ: str, typlist: List[str]) -> bool:
        """Check if type is valid based on input type list
            "string" is special because it can be used for stringlist

        :param typ: the type to check
        :param typlist: the list of type to check
        :return: True on success, False otherwise
        """
        typ_is_str = typ == "string"
        str_list_in_typlist = "stringlist" in typlist

        return typ in typlist or (typ_is_str and str_list_in_typlist)

    def check_next_arg(
        self, atype: str, avalue: str, add: bool = True, check_extension: bool = True
    ) -> bool:
        """Argument validity checking

        This method is usually used by the parser to check if detected
        argument is allowed for this command.

        We make a distinction between required and optional
        arguments. Optional (or tagged) arguments can be provided
        unordered but not the required ones.

        A special handling is also done for arguments that require an
        argument (example: the :comparator argument expects a string
        argument).

        The "testlist" type is checked separately as we can't know in
        advance how many arguments will be provided.

        If the argument is incorrect, the method raises the
        appropriate exception, or return False to let the parser
        handle the exception.

        :param atype: the argument's type
        :param avalue: the argument's value
        :param add: indicates if this argument should be recorded on success
        :param check_extension: raise ExtensionNotLoaded if extension not
                                loaded
        :return: True on success, False otherwise
        """
        if not self.has_arguments():
            return False
        # a complete command may still accept optional arguments
        condition = self.iscomplete(atype, avalue) and self.nextargpos >= len(
            self.args_definition
        )
        if condition:
            return False

        if self.curarg is not None and "extra_arg" in self.curarg:
            extra_arg = self.curarg["extra_arg"]
            valid = atype in extra_arg["type"] and self.__is_valid_value_for_arg(
                extra_arg, avalue, check_extension
            )
            if valid:
                if add:
                    self.extra_arguments[self.curarg["name"]] = avalue
                self.curarg = None
                return True
            raise BadValue(self.curarg["name"], avalue)

        failed = False
        pos = self.nextargpos
        while pos < len(self.args_definition):
            curarg = self.args_definition[pos]
            if curarg.get("required", False):
                if curarg["type"] == ["testlist"]:
                    if atype != "test":
                        failed = True
                    elif add:
                        if not curarg["name"] in self.arguments:
                            self.arguments[curarg["name"]] = []
                        self.arguments[curarg["name"]] += [avalue]
                elif not self.__is_valid_type(
                    atype, curarg["type"]
                ) or not self.__is_valid_value_for_arg(curarg, avalue, check_extension):
                    failed = True
                else:
                    self.curarg = curarg
                    self.rargs_cnt += 1
                    self.nextargpos = pos + 1
                    if add:
                        self.arguments[curarg["name"]] = avalue
                break

            condition = atype in curarg["type"] and self.__is_valid_value_for_arg(
                curarg, avalue, check_extension
            )
            if condition:
                ext = curarg.get("extension")
                condition = (
                    check_extension
                    and ext
                    and ext not in parser_state.loaded_extensions
                )
                if condition:
                    raise ExtensionNotLoaded(ext)
                if "tag" in curarg["type"] and curarg["name"] in self.arguments:
                    # e.g. ":is :contains" or, for set, ":lower :upper"
                    raise BadArgument(self.name, avalue, "a single %s" % curarg["name"])
                condition = "extra_arg" in curarg and (
                    "valid_for" not in curarg["extra_arg"]
                    or avalue in curarg["extra_arg"]["valid_for"]
                )
                if condition:
                    self.curarg = curarg
                if add:
                    self.arguments[curarg["name"]] = avalue
                if "tag" not in curarg["type"]:
                    # optional positional argument: the next one comes after
                    self.nextargpos = pos + 1
                break

            pos += 1
        else:
            # no argument definition matches
            return False

        if failed:
            raise BadArgument(self.name, avalue, self.args_definition[pos]["type"])
        return True

    def __contains__(self, name: str) -> bool:
        """Check if argument is provided with command."""
        return name in self.arguments

    def __getitem__(self, name: str) -> Any:
        """Shorcut to access a command argument

        :param name: the argument's name
        """
        found = False
        for ad in self.args_definition:
            if ad["name"] == name:
                found = True
                break
        if not found:
            raise KeyError(name)
        if name not in self.arguments:
            raise KeyError(name)
        return self.arguments[name]


class ControlCommand(Command):
    """Indermediate class to represent "control" commands"""

    _type = "control"


class RequireCommand(ControlCommand):
    """The 'require' command

    Loaded extension names are stored in parser_state, so we can check
    for unloaded extensions during the parsing.
    """

    args_definition = [
        {"name": "capabilities", "type": ["string", "stringlist"], "required": True}
    ]

    def complete_cb(self):
        if not isinstance(self.arguments["capabilities"], list):
            exts = [self.arguments["capabilities"]]
        else:
            exts = self.arguments["capabilities"]
        for ext in exts:
            ext = ext.strip('"')
            if ext not in parser_state.loaded_extensions:
                parser_state.loaded_extensions.append(ext)


class IfCommand(ControlCommand):
    accept_children = True

    args_definition = [{"name": "test", "type": ["test"], "required": True}]

    def get_expected_first(self) -> List[str]:
        return ["identifier"]


class ElsifCommand(ControlCommand):
    accept_children = True
    must_follow = ["if", "elsif"]
    args_definition = [{"name": "test", "type": ["test"], "required": True}]

    def get_expected_first(self) -> List[str]:
        return ["identifier"]


class ElseCommand(ControlCommand):
    accept_children = True
    must_follow = ["if", "elsif"]
    args_definition = []


class ActionCommand(Command):
    """Indermediate class to represent "action" commands"""

    _type = "action"

    def args_as_tuple(self):
        args = []
        for argdef in self.args_definition:
            unquote = False
            if argdef["name"] not in self.arguments:
                continue
            value = self.arguments[argdef["name"]]
            atype = argdef["type"]
            if "tag" in atype:
                args.append(value)
                if argdef["name"] in self.extra_arguments:
                    value = self.extra_arguments[argdef["name"]]
                    atype = argdef["extra_arg"]["type"]
                else:
                    continue
            condition = "string" in atype or "stringlist" in atype
            if condition:
                unquote = True
            if unquote:
                args.append(tools.unquote_arg(value))
                continue
            args.append(value)
        return (self.name,) + tuple(args)


class StopCommand(ActionCommand):
    args_definition = []


class FileintoCommand(ActionCommand):
    extension = "fileinto"
    args_definition = [
        {
            "name": "copy",
            "type": ["tag"],
            "values": [":copy"],
            "required": False,
            "extension": "copy",
        },
        {
            "name": "create",
            "type": ["tag"],
            "values": [":create"],
            "required": False,
            "extension": "mailbox",
        },
        {
            "name": "flags",
            "type": ["tag"],
            "values": [":flags"],
            "extra_arg": {"type": ["string", "stringlist"]},
            "extension": "imap4flags",
        },
        {"name": "mailbox", "type": ["string"], "required": True},
    ]


class RedirectCommand(ActionCommand):
    args_definition = [
        {
            "name": "copy",
            "type": ["tag"],
            "values": [":copy"],
            "required": False,
            "extension": "copy",
        },
        {"name": "address", "type": ["string"], "required": True},
    ]


class RejectCommand(ActionCommand):
    extension = "reject"
    args_definition = [{"name": "text", "type": ["string"], "required": True}]


class KeepCommand(ActionCommand):
    args_definition = [
        {
            "name": "flags",
            "type": ["tag"],
            "values": [":flags"],
            "extra_arg": {"type": ["string", "stringlist"]},
            "extension": "imap4flags",
        },
    ]


class DiscardCommand(ActionCommand):
    args_definition = []


class _FlagActionCommand(ActionCommand):
    """imap4flags extension: base class of setflag, addflag and removeflag."""

    args_definition = [
        {"name": "variable-name", "type": ["string"], "required": False},
        {"name": "list-of-flags", "type": ["string", "stringlist"], "required": True},
    ]
    extension = "imap4flags"
    non_deterministic_args = True

    def reassign_arguments(self):
        """Deal with optional string before a required one."""
        condition = (
            "variable-name" in self.arguments and "list-of-flags" not in self.arguments
        )
        if condition:
            self.arguments["list-of-flags"] = self.arguments.pop("variable-name")
            self.rargs_cnt = 1


class SetflagCommand(_FlagActionCommand):
    """imap4flags extension: setflag."""


class AddflagCommand(_FlagActionCommand):
    """imap4flags extension: addflag."""


class RemoveflagCommand(_FlagActionCommand):
    """imap4flags extension: removeflag."""


class NotifyCommand(ActionCommand):
    """
    Notify extension

    https://datatracker.ietf.org/doc/html/rfc5435
    """

    extension = "enotify"
    args_definition = [
        {
            "name": "from",
            "type": ["tag"],
            "values": [":from"],
            "required": False,
            "extra_arg": {"type": "string", "required": True},
        },
        {
            "name": "importance",
            "type": ["tag"],
            "values": [":importance"],
            "required": False,
            "extra_arg": {"type": "string", "required": True},
        },
        {
            "name": "options",
            "type": ["tag"],
            "values": [":options"],
            "required": False,
            "extra_arg": {"type": "stringlist", "required": True},
        },
        {
            "name": "message",
            "type": ["tag"],
            "values": [":message"],
            "required": False,
            "extra_arg": {"type": "string", "required": True},
        },
        {"name": "method", "type": ["string"], "required": True},
    ]


class TestCommand(Command):
    """Indermediate class to represent "test" commands"""

    _type = "test"


class AddressCommand(TestCommand):
    args_definition = [
        comparator,
        address_part,
        match_type,
        {"name": "header-list", "type": ["string", "stringlist"], "required": True},
        {"name": "key-list", "type": ["string", "stringlist"], "required": True},
    ]

    def args_as_tuple(self):
        """Return arguments as a list."""
        return (
            "address",
            self.arguments.get("match-type", ":is"),
            tools.unquote_arg(self.arguments["header-list"]),
            tools.unquote_arg(self.arguments["key-list"]),
        )


class AllofCommand(TestCommand):
    accept_children = True
    variable_args_nb = True

    args_definition = [{"name": "tests", "type": ["testlist"], "required": True}]

    def get_expected_first(self) -> List[str]:
        return ["left_parenthesis"]


class AnyofCommand(TestCommand):
    accept_children = True
    variable_args_nb = True

    args_definition = [{"name": "tests", "type": ["testlist"], "required": True}]

    def get_expected_first(self) -> List[str]:
        return ["left_parenthesis"]


class EnvelopeCommand(TestCommand):
    args_definition = [
        comparator,
        address_part,
        match_type,
        {"name": "header-list", "type": ["string", "stringlist"], "required": True},
        {"name": "key-list", "type": ["string", "stringlist"], "required": True},
    ]
    extension = "envelope"

    def args_as_tuple(self):
        """Return arguments as a list."""
        result = ("envelope", self.arguments.get("match-type", ":is"))
        for name in ["header-list", "key-list"]:
            value = tools.unquote_arg(self.arguments[name])
            result += (value if isinstance(value, list) else [value],)
        return result


class ExistsCommand(TestCommand):
    args_definition = [
        {"name": "header-names", "type": ["string", "stringlist"], "required": True}
    ]

    def args_as_tuple(self):
        """FIXME: en fonction de la manière dont la commande a été générée
        (factory ou parser), le type des arguments est différent :
        string quand ça vient de la factory ou type normal depuis le
        parser. Il faut uniformiser tout ça !!

        """
        value = tools.unquote_arg(self.arguments["header-names"])
        if not isinstance(value, list):
            return ("exists", value)
        return ("exists",) + tuple(value)


class TrueCommand(TestCommand):
    args_definition = []

    def args_as_tuple(self):
        return ("true",)


class FalseCommand(TestCommand):
    args_definition = []

    def args_as_tuple(self):
        return ("false",)


class HeaderCommand(TestCommand):
    args_definition = [
        comparator,
        match_type,
        {"name": "header-names", "type": ["string", "stringlist"], "required": True},
        {"name": "key-list", "type": ["string", "stringlist"], "required": True},
    ]

    def args_as_tuple(self):
        """Return arguments as a list."""
        return (
            tools.unquote_arg(self.arguments["header-names"]),
            self.arguments.get("match-type", ":is"),
            tools.unquote_arg(self.arguments["key-list"]),
        )


class BodyCommand(TestCommand):
    """Body extension.

    See https://tools.ietf.org/html/rfc5173.
    """

    args_definition = [
        comparator,
        match_type,
        {
            "name": "body-transform",
            "values": [":raw", ":content", ":text"],
            "extra_arg": {"type": "stringlist", "valid_for": [":content"]},
            "type": ["tag"],
            "required": False,
        },
        {"name": "key-list", "type": ["string", "stringlist"], "required": True},
    ]
    extension = "body"

    def args_as_tuple(self):
        """Return arguments as a list."""
        result = ("body",)
        result = result + (
            self.arguments.get("body-transform", ":text"),
            self.arguments.get("match-type", ":is"),
        )
        value = tools.unquote_arg(self.arguments["key-list"])
        result += tuple(value) if isinstance(value, list) else (value,)
        return result


class NotCommand(TestCommand):
    accept_children = True

    args_definition = [{"name": "test", "type": ["test"], "required": True}]

    def get_expected_first(self):
        return ["identifier"]


class SizeCommand(TestCommand):
    args_definition = [
        {
            "name": "comparator",
            "type": ["tag"],
            "values": [":over", ":under"],
            "required": True,
        },
        {"name": "limit", "type": ["number"], "required": True},
    ]

    def args_as_tuple(self):
        return ("size", self.arguments["comparator"], self.arguments["limit"])


class HasflagCommand(TestCommand):
    """imap4flags extension: hasflag."""

    args_definition = [
        comparator,
        match_type,
        {"name": "variable-list", "type": ["string", "stringlist"], "required": False},
        {"name": "list-of-flags", "type": ["string", "stringlist"], "required": True},
    ]
    extension = "imap4flags"
    non_deterministic_args = True

    def reassign_arguments(self):
        """Deal with optional stringlist before a required one."""
        condition = (
            "variable-list" in self.arguments and "list-of-flags" not in self.arguments
        )
        if condition:
            self.arguments["list-of-flags"] = self.arguments.pop("variable-list")
            self.rargs_cnt = 1


class DateCommand(TestCommand):
    """date command, part of the date extension.

    https://tools.ietf.org/html/rfc5260#section-4
    """

    extension = "date"
    args_definition = [
        {
            "name": "zone",
            "type": ["tag"],
            "values": [":zone", ":originalzone"],
            "extra_arg": {"type": "string", "valid_for": [":zone"]},
            "required": False,
        },
        comparator,
        match_type,
        {"name": "header-name", "type": ["string"], "required": True},
        {"name": "date-part", "type": ["string"], "required": True},
        {"name": "key-list", "type": ["string", "stringlist"], "required": True},
    ]


class CurrentdateCommand(TestCommand):
    """currentdate command, part of the date extension.

    http://tools.ietf.org/html/rfc5260#section-5
    """

    extension = "date"
    args_definition = [
        {
            "name": "zone",
            "type": ["tag"],
            "values": [":zone"],
            "extra_arg": {"type": "string"},
            "required": False,
        },
        comparator,
        match_type,
        {"name": "date-part", "type": ["string"], "required": True},
        {"name": "key-list", "type": ["string", "stringlist"], "required": True},
    ]

    def args_as_tuple(self):
        """Return arguments as a list."""
        result = ("currentdate",)
        if "zone" in self.arguments:
            result += (":zone", tools.unquote(self.extra_arguments["zone"]))
        result += (self.arguments.get("match-type", ":is"),)
        if result[-1] in [":count", ":value"]:
            result += (tools.unquote(self.extra_arguments["match-type"]),)
        result += (tools.unquote(self.arguments["date-part"]),)
        value = tools.unquote_arg(self.arguments["key-list"])
        result += tuple(value) if isinstance(value, list) else (value,)
        return result


class EnvironmentCommand(TestCommand):
    """
    environment test.

    https://datatracker.ietf.org/doc/html/rfc5183
    """

    extension = "environment"
    args_definition = [
        comparator,
        match_type,
        {"name": "name", "type": ["string"], "required": True},
        {"name": "key-list", "type": ["string", "stringlist"], "required": True},
    ]


class VacationCommand(ActionCommand):
    extension = "vacation"
    args_definition = [
        {
            "name": "subject",
            "type": ["tag"],
            "values": [":subject"],
            "extra_arg": {"type": "string"},
            "required": False,
        },
        {
            "name": "days",
            "type": ["tag"],
            "values": [":days"],
            "extra_arg": {"type": "number"},
            "required": False,
        },
        {
            "name": "seconds",
            "type": ["tag"],
            "extension_values": {":seconds": "vacation-seconds"},
            "extra_arg": {"type": "number"},
            "required": False,
        },
        {
            "name": "from",
            "type": ["tag"],
            "values": [":from"],
            "extra_arg": {"type": "string"},
            "required": False,
        },
        {
            "name": "addresses",
            "type": ["tag"],
            "values": [":addresses"],
            "extra_arg": {"type": ["string", "stringlist"]},
            "required": False,
        },
        {
            "name": "handle",
            "type": ["tag"],
            "values": [":handle"],
            "extra_arg": {"type": "string"},
            "required": False,
        },
        {"name": "mime", "type": ["tag"], "values": [":mime"], "required": False},
        {"name": "reason", "type": ["string"], "required": True},
    ]


class SetCommand(ActionCommand):
    """set action, part of the variables extension

    http://tools.ietf.org/html/rfc5229
    """

    extension = "variables"
    # one argument per modifier precedence level (RFC 5229, section 4.1)
    args_definition = [
        {
            "name": "case",
            "type": ["tag"],
            "values": [":lower", ":upper"],
            "required": False,
        },
        {
            "name": "first-case",
            "type": ["tag"],
            "values": [":lowerfirst", ":upperfirst"],
            "required": False,
        },
        {
            "name": "quotewildcard",
            "type": ["tag"],
            "values": [":quotewildcard"],
            "required": False,
        },
        {
            "name": "encoding",
            "type": ["tag"],
            "extension_values": {":quoteregex": "regex", ":encodeurl": "enotify"},
            "required": False,
        },
        {"name": "length", "type": ["tag"], "values": [":length"], "required": False},
        {"name": "name", "type": ["string"], "required": True},
        {"name": "value", "type": ["string"], "required": True},
    ]


def add_commands(cmds):
    """
    Adds one or more commands to the module namespace.
    Commands must end in "Command" to be added.
    Example (see tests/parser.py):
    sievelib.commands.add_commands(MytestCommand)

    :param cmds: a single Command Object or list of Command Objects
    """
    if not isinstance(cmds, Iterable):
        cmds = [cmds]

    for command in cmds:
        if command.__name__.endswith("Command"):
            globals()[command.__name__] = command


def get_command_instance(
    name: str, parent: Optional[Command] = None, checkexists: bool = True
) -> Command:
    """Try to guess and create the appropriate command instance

    Given a command name (encountered by the parser), construct the
    associated class name and, if known, return a new instance.

    If the command is not known or has not been loaded using require,
    an UnknownCommand exception is raised.

    :param name: the command's name
    :param parent: the eventual parent command
    :return: a new class instance
    """
    cls = globals().get("%sCommand" % name.lower().capitalize())
    # only concrete commands: skip base classes and other module globals
    if not (
        isinstance(cls, type)
        and issubclass(cls, Command)
        and hasattr(cls, "args_definition")
    ):
        raise UnknownCommand(name)
    condition = (
        checkexists
        and cls.extension
        and cls.extension not in parser_state.loaded_extensions
    )
    if condition:
        raise ExtensionNotLoaded(cls.extension)
    return cls(parent)
