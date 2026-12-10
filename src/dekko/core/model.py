"""Shared data model for the code map: symbols, calls, edges."""

from dataclasses import dataclass, field

# Type-container ``Symbol.kind`` values — every non-callable, non-
# variable definition a language can produce (classes plus the
# interface/enum/struct/record/trait/type_alias shapes other
# languages use for the same "named type" concept). Shared by every
# renderer/summary that used to check ``kind == "class"`` alone and
# would otherwise silently undercount once ``extractor.py`` stopped
# lumping all of these into ``"class"`` (see
# ``extractor._CLASSDEF_KIND``).
TYPE_KINDS = frozenset(
    {
        "class",
        "interface",
        "enum",
        "struct",
        "record",
        "trait",
        "type_alias",
    }
)


@dataclass
class Param:
    """A single function parameter.

    Attributes:
        name: Parameter name as written (display-oriented — carries a
            ``*``/``**``/``...`` prefix for a splat/rest/variadic
            parameter (Kotlin: ``vararg``), a trailing ``?`` for a TS
            optional parameter, and the raw ``self``/``&self``/``&mut
            self`` text for a Rust ``self_parameter``; not a
            normalized identifier).
        type: Declared type, or ``None``.
        has_default: Whether the parameter carries a default value
            (Python ``default_parameter``/``typed_default_parameter``,
            JS ``assignment_pattern``, TS ``optional_parameter`` or a
            ``required_parameter`` with a ``value`` field) — makes it
            optional at the call site without being variadic. Used by
            ``resolver._param_arity`` to compute a candidate's minimum
            required-argument count; ``False`` (required) for every
            parameter shape that doesn't set it, including languages
            with no default-parameter syntax at all (Rust, Go, C/C++).
        variadic: Whether the parameter collects zero or more
            arguments (Python ``*args``/``**kwargs``, JS ``...rest``,
            TS ``...rest``, Rust/Go/C/C++ ``...``) — makes the
            candidate's maximum arity unbounded. ``False`` for every
            ordinary parameter.
        receiver: Whether the parameter is a Go method's receiver
            (``s`` in ``func (s *Server) Run()``), recorded so a call
            on it can be typed like ``self``. It is never an argument,
            so arity skips it.
    """

    name: str
    type: str | None = None
    has_default: bool = False
    variadic: bool = False
    receiver: bool = False


@dataclass
class Field:
    """A field a type declares, with the type the resolver can follow.

    Attributes:
        name: Field name as written; a tuple-struct field is named by
            its position (``"0"``, ``"1"``).
        type: Declared type text (generics kept, Go's leading ``*``
            stripped), a type read off a construction call or literal
            initializer, or ``None`` when neither says.
        line: 1-based line of the declaration.
        inferred: Whether ``type`` came from an initializer rather than
            an annotation.
    """

    name: str
    type: str | None = None
    line: int = 0
    inferred: bool = False


def go_embedded_name(type_text: str) -> str:
    """The name Go gives an embedded field: its type's own name.

    ``*pkg.Base[T]`` embeds a field called ``Base``, so a ``Field``
    whose name is that of its own type is an embedding, and its type's
    methods are the struct's.

    Args:
        type_text: The embedded type as written.

    Returns:
        The bare type name.
    """
    bare = type_text.lstrip("*").split("[", 1)[0]

    return bare.rsplit(".", 1)[-1]


@dataclass
class Symbol:
    """A function, method, or class definition found in a file.

    Attributes:
        id: Stable identifier, ``relpath::Qualified.name``. When a
            file defines more than one symbol with the same
            ``(path, qualname)`` — an overload set, e.g. Java/C++
            method overloading, or a same-name closure-local helper —
            every id past the first gets a ``#N`` suffix
            (``#2``, ``#3``, ...) in definition order, keeping every
            symbol's id unique within the map even though ``path``
            and ``qualname`` alone can't tell them apart (see
            ``extractor._make_symbol``'s ``seen`` dict). A Java
            record's canonical constructor (header or compact) is
            numbered after its declared constructors, so an upgrade
            that starts extracting a new shape never renumbers an
            existing symbol. Notes,
            call-graph edges, and every other id-keyed structure key
            off this already-disambiguated id, not off the bare
            ``path::qualname`` form.
        name: Bare name of the symbol.
        qualname: Name qualified by its container, e.g. ``Config.load``.
        kind: One of ``function``, ``method``, ``variable`` (module-
            scope ``const``/``let`` exports in JS/TS; a plain data
            binding, not a callable), or one of ``TYPE_KINDS``
            (``class``, ``interface``, ``enum``, ``struct``,
            ``record``, ``trait``, ``type_alias``) for named-type
            definitions.
        path: Repo-relative POSIX path of the defining file.
        language: Language name from the registry.
        params: Ordered parameters with types when declared.
        returns: Declared return type, or ``None``.
        start_line: 1-based first line of the definition.
        end_line: 1-based last line of the definition.
        decorated: Whether the definition carries a decorator,
            attribute, or annotation (used by ``unused`` to treat
            framework-invoked symbols as roots).
        exported: Whether the language marks the symbol as part of the
            public surface (Rust ``pub``, Java ``public``, JS/TS
            ``export``); language-implicit visibility (Go capitals,
            Python dunders) is derived at analysis time, not here.
        doc: First line of the symbol's docstring or doc comment, or
            ``None`` when none was found (best-effort, per language).
        test: Whether the symbol is classified as test code — either
            because the defining file is (path-based; see
            ``classify.is_test_path``, applied in
            ``repo_ops.map_repository``; this is the broad "test code"
            level that includes test-support directories, not the
            narrower "test file" level ``affected`` reports)
            or because Rust compiles it only under ``cargo test``: an
            enclosing ``#[cfg(test)]`` item or module, an inline
            ``mod tests``, a file opening with ``#![cfg(test)]``
            (``rust_cfg.in_test_scope``, per symbol at extraction),
            or a whole file declared out of line as ``#[cfg(test)]
            mod x;`` from its parent (``repo_ops``, across files).
            The signals only ever add ``True``, never reset a
            ``True`` back to ``False``.
        in_literal: Whether the definition is a member of an object
            literal (JS/TS/TSX ``method_definition`` whose parent is
            an ``object``: a getter, setter or shorthand method in
            ``{ ... }``). Such a member is reached through the object
            it belongs to (``cmd.isHidden``, a read the call graph
            never sees), so ``unused`` weighs property-read evidence
            for it differently from a free function.
        literal_consumer: For an object-literal member whose outermost
            enclosing literal is a direct argument of a call, that
            call's callee text as the call extractor renders it
            (``createReconciler``, ``deps.callModel``); ``None``
            otherwise. When the callee's head is a binding imported
            from outside the repo, the literal was handed to that
            package and its members are entry points, not dead code.
        visibility: How far a JVM method or constructor can be named
            from, after its enclosing types narrow it: ``"private"``
            for its own file only (Java's narrowest is ``private``, or
            Kotlin's declaration or an enclosing class or object is
            ``private``), ``"package"`` for its own Java package only
            (package-private, not an interface member), ``None`` for no
            limit dekko applies (``public``, ``protected``, Kotlin
            ``internal``, a member of an anonymous or local class, and
            every other language and kind). TypeScript: ``"private"``
            for a method marked ``private``. C++: ``"private"`` for a
            definition with internal linkage (``static``, or in an
            unnamed namespace) outside any class body. The resolver
            vetoes a pick the call site can't reach.
        fields: The fields a type declares, in source order. Only
            type-kind symbols (``TYPE_KINDS``) carry them; the resolver
            walks a chained receiver (``self.hub.call()``) through them.
        scope: For a JS/TS function declared inside another function
            (``function poll()``, ``const helper = () => ..``), the
            first and last line of the block that declares it: a bare
            call there names it. ``None`` at module level, for a
            ``let``/``var`` helper (it can be reassigned) and for an
            object-literal member (it escapes with its object).
    """

    id: str
    name: str
    qualname: str
    kind: str
    path: str
    language: str
    params: list[Param] = field(default_factory=list)
    returns: str | None = None
    start_line: int = 0
    end_line: int = 0
    decorated: bool = False
    exported: bool = False
    doc: str | None = None
    test: bool = False
    in_literal: bool = False
    literal_consumer: str | None = None
    visibility: str | None = None
    fields: list[Field] = field(default_factory=list)
    scope: tuple[int, int] | None = None


@dataclass
class RawCall:
    """A call expression as written, before resolution.

    Attributes:
        caller_id: Symbol id of the enclosing definition, or ``None``
            for module/top-level calls.
        path: File the call appears in.
        text: Full callee text as written (``mod.func``, ``a::b``).
        name: Base identifier (last path/attribute segment).
        receiver: Leading segment when present (``self``, ``obj``,
            module alias), else ``None``.
        line: 1-based line of the call.
        arg_count: Number of arguments written at this call site
            (``argument_list``/``arguments`` node's named-child
            count), or ``None`` when the call's language doesn't
            capture an ``@args`` node at all (every Tier-2/generic-
            grammar language — see ``extractor_generic.py`` — or an
            args-capture miss on a Tier-1 language). Read by
            ``resolver._arity_plausible`` to gate the single-candidate
            resolution rung; ``None`` is the safe "no signal" value,
            never treated as "zero arguments written."
        arg_kinds: What each written argument visibly is, one entry
            per argument (``string``, ``class``, ``bool``, ``int``,
            ``char``, ``null``, ``new:<Type>``, ``lambda``,
            ``type:<Type>``, or ``?`` for anything an expression's text
            can't tell). A plain name or ``this.x`` takes the kind its
            declared type implies: ``String s`` is ``string``, ``File
            f`` is ``type:File``. Set only for a Java construction or
            method call with at least one argument that isn't ``?``;
            ``None`` otherwise. Read by ``resolver._pick_constructor``
            and ``resolver._java_overloads_by_count`` to rule out an
            overload whose parameter a literal can't be.
        bound: What the callee text's first segment is lexically bound
            to (the receiver's head for ``x.m()``, the name itself for
            a bare ``f()``): ``"param"``, ``"local"``, or ``None`` for
            anything else (a symbol, an import, ``this``, a field, or a
            language with no ``binding_query``). Read by the resolver:
            a bare name that is a parameter or a local is not a field of
            the enclosing type, and a bare call to a parameter is not a
            call to a repo function of that name.
        anonymous: Whether the call sits inside a Java anonymous class
            body (``new Foo() { .. }``, an enum constant with a body),
            at any depth. That class's supertype isn't recorded, so the
            resolver can't read the scope a simple name is looked up
            in there. Always ``False`` outside Java.
        receiver_type: The type the receiver's head was declared with,
            as written. C++: when that head is a local (``bound ==
            "local"``: ``mlir::ShapedType``, ``const OpContext*``), or
            the target of a cast it was initialized from (``auto t =
            cast<T>(..)`` records ``T``). JS/TS: when that head is a
            local, or an unbound name declared at module level, whose
            declaration carries an annotation (``let c:
            AbortController | undefined``) or an initializer that names
            a type (``new Gate<M>()``, ``e as Foo``, ``await
            fetch(..)`` as ``Response``). Java: when the receiver is one
            plain name bound to a parameter or a local
            (``MultipartConfigElement``, ``Map<String, String>``,
            ``var``), or the head of a chain whose calls take no
            arguments (``ds`` in ``ds.getConnection().getMetaData()
            .getURL()``, or ``this.x``). ``None`` when the declaration
            says nothing (``auto x = f()``, an untyped lambda
            parameter other than ``(x)`` passed last right after
            ``X.class`` to a Java method, which is an ``X``), the head
            is neither, or the language doesn't record it (only C++,
            Java, JS/TS and Rust do). Rust: the primitive number a
            receiver visibly is (a literal, an ``as`` cast to a number,
            arithmetic on one: ``(x - 1.0).abs()`` records ``f64``).
            Read by the resolver's receiver walk, like a typed
            parameter.
        receiver_init: Java only: the class a local receiver is built
            from where it is declared (``Resource res = new
            OriginTrackedResource(..)`` records
            ``OriginTrackedResource``), without type arguments.
            ``None`` for any other initializer, a parameter, or another
            language. The resolver reads it when ``receiver_type`` is
            outside the repo: an in-repo class built right there is
            what the call reaches.
    """

    caller_id: str | None
    path: str
    text: str
    name: str
    receiver: str | None = None
    line: int = 0
    arg_count: int | None = None
    arg_kinds: tuple[str, ...] | None = None
    bound: str | None = None
    anonymous: bool = False
    receiver_type: str | None = None
    receiver_init: str | None = None


@dataclass
class RawRef:
    """A bare identifier used as a value (not invoked), before resolution.

    Structurally mirrors ``RawCall`` so ``resolver.py``'s resolution
    ladder can be reused unmodified, but represents a different kind
    of usage entirely: an object-literal property value, array
    element, call argument, or assignment/declarator right-hand side
    — a function passed *by reference* rather than called. Kept as
    its own type, resolved into its own ``referenced``/
    ``referenced_in``/``referenced_out`` tables (never merged with
    ``calls_in``/``calls_out``), so a caller can always tell "this was
    wired up as a callback" apart from "this was invoked here" (bug
    #2b — a bare-reference callback used to be invisible to
    ``get_callers``/``unused``/fan-in entirely).

    Attributes:
        caller_id: Symbol id of the enclosing definition, or ``None``
            for module/top-level references.
        path: File the reference appears in.
        name: The referenced identifier.
        receiver: Always ``None`` — a raw reference is always a bare
            identifier, never a ``.`` accessor. Present only so the
            call-resolution ladder's shared helpers work unmodified.
        line: 1-based line of the reference.
        arg_count: Always ``None`` — a bare reference has no argument
            list. Present only for shape parity with ``RawCall`` so
            the resolver's shared ``_pick_candidate`` ladder (see
            ``RawCall.arg_count``) works unmodified across both types.
        bound: What the identifier is lexically bound to, when that is
            a plain local the map does not index: ``"param"`` or
            ``"local"``. ``None`` for a free, module-level or
            import-bound name, and for every language without a
            ``LanguageSpec.binding_query``. A tag rather than a filter
            in the extractor on purpose: whether a bound reference
            still earns an edge (a pytest fixture parameter does) is a
            question about the *target*, which only the resolver has.
        anonymous: Whether the reference sits inside a Java anonymous
            class body; see ``RawCall.anonymous``.
    """

    caller_id: str | None
    path: str
    name: str
    receiver: str | None = None
    line: int = 0
    arg_count: int | None = None
    bound: str | None = None
    anonymous: bool = False


@dataclass
class RawRead:
    """A property read (``x.name``, ``const { name } = x``) as written.

    A member access that is neither invoked at that site nor assigned
    to: the shape through which a getter, an object-literal handler or
    an interface property is used. Deliberately never resolved into an
    edge: property names are far too common for a name match to pick
    a definition (on one repository the single symbol named ``type``
    had 2,735 ``msg.type`` reads against it), so a read is evidence
    that ``dekko unused``'s dispatch check weighs, never a "used"
    verdict. Only the name is kept: the receiver is the thing this
    can't resolve.

    Attributes:
        caller_id: Symbol id of the enclosing definition, or ``None``
            for module/top-level reads.
        path: File the read appears in.
        name: The property name read.
        line: 1-based line of the read.
    """

    caller_id: str | None
    path: str
    name: str
    line: int = 0


@dataclass
class RawHeritage:
    """A heritage clause (extends/implements/impl-for/embeds) as
    written, before resolution.

    Unlike ``RawCall.caller_id``, ``subtype_id`` is usually non-empty
    — a heritage clause almost always appears attached to a
    ``TYPE_KINDS`` definition already extracted as its own ``Symbol``
    by the time heritage extraction runs (there's no "module-level
    heritage" the way there's a module-level call). The one exception
    is ``subtype_name`` below.

    Attributes:
        subtype_id: Symbol id of the type declaring this clause, or
            ``""`` when the extractor found the clause but not the
            implementing type's own definition (see
            ``subtype_name``) — never ``None``, since an empty string
            is enough to make every existing ``if h.subtype_id:``-
            shaped check work unmodified.
        path: File the clause appears in.
        text: Full supertype text as written (``Base``, ``mod::Trait``,
            ``pkg.Interface``).
        name: Base identifier (last path/attribute segment) — mirrors
            ``RawCall.name`` so the resolver's existing candidate
            ladder (``_pick_candidate``) works unmodified.
        receiver: Leading qualifier segment when present, else
            ``None`` — mirrors ``RawCall.receiver``.
        relation: How the subtype relates to the supertype:
            ``"extends"`` (class/interface extends), ``"implements"``
            (class implements interface), ``"impl"`` (Rust
            ``impl Trait for Type``), or ``"embeds"`` (Go anonymous
            struct field, not yet produced by any extractor).
        line: 1-based line of the clause.
        subtype_name: Extractor ``_heritage_rust_impl``: a Rust ``impl
            Trait for Type`` block is resolved to its own ``subtype_id``
            by same-file name lookup against ``Type`` — ordinary Rust
            layout often puts the impl block in a sibling file
            (``render.rs``) from the struct it's for
            (``text_finder.rs``), so no same-file symbol exists to
            attach to and the clause used to be silently dropped at
            extraction, before the resolver ever saw it. When that
            same-file lookup fails, the extractor emits the clause
            anyway with ``subtype_id=""`` and this field set to the
            written type name instead, so ``resolver.resolve_heritage``
            can resolve the subject itself (repo-wide, by name and
            crate) before resolving the supertype the normal way. Empty
            whenever ``subtype_id`` is already non-empty.
    """

    subtype_id: str
    path: str
    text: str
    name: str
    receiver: str | None = None
    relation: str = "extends"
    line: int = 0
    subtype_name: str = ""


@dataclass
class RawThrow:
    """A raise/throw site (or Java ``throws``-clause entry) as written,
    before resolution.

    Covers two distinct syntactic sources that both describe "what
    this function's error surface includes": an actual raise/throw
    statement, and (Java only) a method's declared ``throws IOException``
    checked-exception clause — the latter attributed to the declaring
    method the same way a throw statement is, since both answer the
    same "what can calling this raise" question (see
    ``languages.LanguageSpec.throw_query``'s docstring for why these
    share one query/model shape rather than a separate field).

    Attributes:
        caller_id: Symbol id of the enclosing definition, or ``None``
            for a module-level throw site.
        path: File the throw appears in.
        text: Full raised-expression text as written, or ``None`` for
            a bare re-raise (Python bare ``raise``, C++ bare
            ``throw;``) — a re-raise propagates whatever exception is
            currently being handled, not a new, name-able type.
        name: Base identifier of the raised type when determinable
            (``None`` for a bare re-raise or a non-type-constructor
            throw expression, e.g. JS ``throw "a string"``).
        line: 1-based line of the throw (or, for a Java ``throws``-
            clause entry, the line of the clause itself).
    """

    caller_id: str | None
    path: str
    text: str | None
    name: str | None
    line: int = 0


@dataclass
class RawCatch:
    """An except/catch clause as written, before resolution.

    Attributes:
        caller_id: Symbol id of the enclosing definition, or ``None``
            for a module-level catch clause.
        path: File the catch appears in.
        types: Caught type names, as written — empty list for a bare
            ``except:`` (Python), catch-all ``catch (...)`` (C++), or
            an untyped JS/older-TS ``catch (e)`` (JS/TS never
            type-discriminate a caught value; see ``bare``), all of
            which catch everything — this empty-list shape must not
            be confused with "catches nothing."
        bare: Whether this clause is a catch-all that matches
            regardless of the raised type — kept explicit rather than
            inferred from ``types == []``, since an unresolvable/
            unrecognized type annotation would also produce an empty
            ``types`` list and must not be conflated with a
            deliberate catch-all.
        line: 1-based line of the clause.
    """

    caller_id: str | None
    path: str
    types: list[str] = field(default_factory=list)
    bare: bool = False
    line: int = 0


@dataclass
class ThrowEdge:
    """A resolved raise/throw site: caller -> repo-defined raised type.

    Attributes:
        caller: Symbol id of the function/method whose body raises
            this type, or a module pseudo-id
            (``resolver.MODULE_CALLER_SUFFIX``) for a top-level throw.
        type: Resolved repo-defined raised type's symbol id.
        lines: Sorted, deduplicated 1-based throw-site lines.
    """

    caller: str
    type: str
    lines: list[int] = field(default_factory=list)


@dataclass
class CatchSite:
    """One except/catch clause's location and caught types, resolved.

    Kept as one entry per clause (not collapsed into a caller->type
    edge table the way ``ThrowEdge`` is) since a ``dekko query catches
    Y`` request matches by name against ``type_names`` directly — the
    common case is ``Y`` naming a stdlib/third-party type that was
    never extracted as a repo ``Symbol`` at all, so a caller/type
    edge table keyed on resolved ids would miss the majority of real
    matches.

    Attributes:
        caller: Symbol id of the function/method containing this
            clause, or a module pseudo-id, for a top-level catch.
        path: File the clause appears in.
        type_names: Caught type names as written — empty for a
            catch-all (mirrors ``RawCatch.types``).
        repo_types: Subset of ``type_names`` that resolved to a
            unique repo-defined type, mapped to that type's symbol id
            — kept for summary disclosure only ("N repo-defined, M
            external"); matching a ``dekko query catches Y`` request
            against this clause is done by name, not by this
            resolution (the documented v1 "exact match only" scope,
            no supertype-aware matching).
        bare: Whether this is a catch-all clause — always matches,
            regardless of the raised type.
        line: 1-based line of the clause.
    """

    caller: str
    path: str
    type_names: list[str] = field(default_factory=list)
    repo_types: dict[str, str] = field(default_factory=dict)
    bare: bool = False
    line: int = 0


@dataclass
class EnvRead:
    """A statically-known environment-variable read call site.

    A deliberately scoped detector, not a resolver: the literal key
    text *is* the fully-resolved fact, so unlike every other fact this
    module models, there is no separate raw/resolved pair and no
    resolution pass at all (see ``languages.LanguageSpec.
    env_read_query``'s docstring).
    Config-value *flow* (assignment tracking, override detection,
    config-file parsing) is explicitly out of scope — this only
    records where a known ``getenv``-shaped call reads a literal key.

    Attributes:
        caller_id: Symbol id of the enclosing definition, or ``None``
            for a module-level read.
        path: File the read appears in.
        key: The literal env-var name read, exactly as written (no
            normalization — ``"PORT"`` and ``"port"`` are kept
            distinct, since environment variable names are commonly
            case-sensitive by OS convention and this design does not
            guess at case-insensitivity).
        call: The matched call shape as written (``os.getenv``,
            ``os.environ.get``, ``os.environ[]``, ``process.env``,
            ``process.env[]``, ``System.getenv``, ``std::env::var``/
            ``env::var``/``env::var_os``, ``os.Getenv``/
            ``os.LookupEnv``, ``getenv``) — kept for disclosure, so an
            agent can see which idiom was used without a second
            lookup, and so the same key read via two different idioms
            in one file surfaces as two distinct entries.
        line: 1-based line of the read.
    """

    caller_id: str | None
    path: str
    key: str
    call: str
    line: int = 0


@dataclass
class Submodule:
    """An out-of-line Rust module declaration: ``mod x;``.

    The declaring file knows the module's name and attributes, and the
    child file holds its code, so whether the child is test code is a
    fact no single file's extraction can settle.
    ``repo_ops.map_repository`` picks the first candidate that exists
    and, for a test-only declaration, flags every symbol in that file
    and its own submodules.

    Attributes:
        candidates: Repo-relative paths the module can live at, in
            rustc's order (``rust_cfg.submodule_candidates``).
        test_only: Whether the declaration sits in a test-only scope
            (``#[cfg(test)] mod x;``, or inside a test module).
        line: 1-based line of the declaration.
    """

    candidates: list[str]
    test_only: bool
    line: int


@dataclass
class TypeUse:
    """A type written where no symbol's signature or field holds it.

    ``Symbol.params``/``Symbol.returns`` hold the annotations of the
    definitions the extractor turns into symbols. Every other
    ``formal_parameters`` node in a file (a returned or callback
    arrow function, a function-typed interface member, a method or
    overload signature, a class-field arrow) is not a symbol, so its
    parameter and return annotations had nowhere to live and
    ``dekko query type`` could not see a type used only there. One
    record per typed parameter and per return type, kept flat so the
    read side matches it with the same token rule it applies to a
    symbol's own signature. The same record holds a type written
    outside any signature (TS only): a variable annotation, a cast, a
    type predicate, an alias body, the type arguments of a call,
    construction or heritage clause, a type parameter's constraint or
    default, and an ``export type { X }`` item. Like ``EnvRead``, this
    is a fully known fact at extraction time: no resolver pass touches
    it and the type text is never turned into an edge.

    Attributes:
        owner_id: Symbol id of the innermost enclosing definition, or
            ``None`` for a module-level site.
        path: File the annotation appears in.
        line: 1-based line of the parameter or return type.
        site: Node type of the function-shaped owner
            (``"arrow_function"``, ``"function_type"``,
            ``"method_signature"``, ...), or of the construct that
            writes a mention (``"variable_declarator"``,
            ``"as_expression"``, ...), kept for disclosure so a row
            can say what kind of site it is.
        usage: ``"param"`` or ``"return"``; for a mention,
            ``"annotation"``, ``"cast"``, ``"predicate"``, ``"alias"``,
            ``"generic"`` or ``"export"``.
        param_name: The parameter's display name (as ``Param.name``),
            or ``None`` for a return-type record or a mention.
        type: The annotation text, normalized the way ``Param.type``
            and ``Symbol.returns`` are (leading ``:`` stripped).
    """

    owner_id: str | None
    path: str
    line: int
    site: str
    usage: str
    param_name: str | None
    type: str


@dataclass
class Import:
    """A name imported into a file.

    Attributes:
        path: File the import appears in.
        name: Local binding name.
        source: Module/path string the name comes from.
    """

    path: str
    name: str
    source: str


@dataclass
class Reexport:
    """One name a JS/TS file exports without declaring it there.

    ``export { B as C } from "./a"`` is ``Reexport("C", "B", "./a")``.
    A star is ``("*", "*", "./s")``, a namespace ``export * as ns from
    "./n"`` is ``("ns", "*", "./n")``. A record with no ``source``
    renames something the file itself holds: ``export { a as b }`` is
    ``("b", "a", "")``, and a named default export (``export default
    function Foo``, ``export default Foo;``) is ``("default", "Foo",
    "")``.

    Attributes:
        name: The exported name, ``"*"`` for a star.
        original: The name on the other side: in ``source`` when there
            is one, else in this file. ``"*"`` or ``"default"`` as
            written.
        source: The module specifier, ``""`` for a local export.
    """

    name: str
    original: str
    source: str


@dataclass
class FileMap:
    """Everything extracted from a single source file.

    Attributes:
        refs: Bare-identifier value references (JS/TS/TSX only as of
            this writing — see ``languages.LanguageSpec.
            reference_query``).
        reads: Property reads, ``x.name`` not called and not assigned
            (JS/TS/TSX only — see ``languages.LanguageSpec.
            read_query`` and ``RawRead`` for why these never become
            edges).
        throws: Raise/throw sites and (Java) declared ``throws``-clause
            entries (Python/Java/C++/JS/TS only — see
            ``languages.LanguageSpec.throw_query``).
        catches: Except/catch clauses (Python/Java/C++/JS/TS only —
            see ``languages.LanguageSpec.catch_query``).
        env_reads: Statically-known environment-variable read call
            sites (Python/JS/TS/Java/Rust/Go/C/C++ — see
            ``languages.LanguageSpec.env_read_query``). Already fully
            resolved at extraction time — no separate resolver pass
            populates this the way ``calls``/``heritage``/``throws``
            are turned into edges (see ``model.EnvRead``'s docstring).
        doc: First line of the file's module docstring or leading
            comment, or ``None`` (best-effort, per language).
        enum_variants: ``"Owner::Variant"`` for every *tuple* enum
            variant in this file (Rust only, see ``languages.
            LanguageSpec.enum_variant_query``). Not symbols and not
            written to ``map.json``: a name registry the resolver
            reads so ``Left(x)`` is not taken for ``struct Left`` when
            some enum also has a ``Left(..)`` variant.
        cpp_using: ``"<namespace>=<path>"`` for every namespace-scope
            C++ ``using``-declaration in this file
            (``"tensorflow=tsl::StatusFromTF_Status"`` for
            ``namespace tensorflow { using tsl::StatusFromTF_Status; }``;
            the global namespace is empty). The namespace chain is
            dot-joined like a qualname, the path keeps its ``::`` and
            a leading ``::``, template arguments dropped. Not symbols
            and not written to ``map.json``: a registry the resolver
            reads so ``tensorflow::StatusFromTF_Status(..)`` reaches
            the ``tsl`` function it re-exports.
        cpp_decls: ``"<qualname>/<count>=<defaults>"`` for every C++
            function prototype in this file (C++ only):
            ``"tf.Scope.ToGraph/2=1"`` for ``Status ToGraph(Graph* g,
            Options opts = {});`` in ``class Scope`` in ``namespace
            tf``. The count is the non-variadic parameters, the
            defaults the trailing defaulted ones. Not symbols and not
            written to ``map.json``: a registry the resolver reads so
            a ``.cc`` definition's arity takes the defaults its header
            declares.
        type_aliases: Bare names of type-alias declarations in this
            file (TS/TSX only — see ``languages.LanguageSpec.
            type_alias_query``). Not full symbols, just names: a
            same-file lookup registry so ``query._heritage_external_
            label`` can tell a same-file ``type X = {...}`` apart from
            a genuinely external heritage base.
        type_uses: Parameter/return annotations on function-shaped
            nodes that are not symbols (TS/TSX only — see
            ``languages.LanguageSpec.type_use_query`` and
            ``model.TypeUse``). Written to ``map.json`` as-is; no
            resolver pass involved.
        submodules: Out-of-line ``mod x;`` declarations (Rust only,
            see ``model.Submodule``). Not written to ``map.json``:
            ``repo_ops`` reads them to flag test-only child files.
        reexports: Re-exports and named default exports (JS/TS/TSX
            only, see ``model.Reexport``). Not written to ``map.json``
            as a list: the resolver follows them from an import to
            the declaring file, and the module graph carries each one
            with a source as an edge.
    """

    path: str
    language: str
    symbols: list[Symbol] = field(default_factory=list)
    calls: list[RawCall] = field(default_factory=list)
    refs: list[RawRef] = field(default_factory=list)
    reads: list[RawRead] = field(default_factory=list)
    heritage: list[RawHeritage] = field(default_factory=list)
    throws: list[RawThrow] = field(default_factory=list)
    catches: list[RawCatch] = field(default_factory=list)
    env_reads: list[EnvRead] = field(default_factory=list)
    imports: list[Import] = field(default_factory=list)
    type_aliases: list[str] = field(default_factory=list)
    enum_variants: list[str] = field(default_factory=list)
    cpp_using: list[str] = field(default_factory=list)
    cpp_decls: list[str] = field(default_factory=list)
    type_uses: list[TypeUse] = field(default_factory=list)
    submodules: list[Submodule] = field(default_factory=list)
    reexports: list[Reexport] = field(default_factory=list)
    error: str | None = None
    doc: str | None = None


@dataclass
class Edge:
    """A resolved caller → callee relationship.

    Attributes:
        lines: Sorted, deduplicated 1-based call-site lines in the
            caller's file (one edge may have many sites).
    """

    caller: str
    callee: str
    lines: list[int] = field(default_factory=list)


@dataclass
class ExternalCall:
    """A call whose target is outside the repo.

    Attributes:
        caller: Symbol id of the calling definition; module-level
            calls use the ``path::<module>`` convention.
        callee: Callee text as written (``mod.func``, ``Path``).
        lines: Sorted, deduplicated 1-based call-site lines.
        relation: For a ``heritage_external`` entry only: the clause's
            ``extends``/``implements``/``impl``/``embeds`` (the parser
            always knew it, and an external base used to lose it while
            a resolved one kept it). Always
            ``None`` for call and throws externals.
    """

    caller: str
    callee: str
    lines: list[int] = field(default_factory=list)
    relation: str | None = None


@dataclass
class ReadSite:
    """Every read of one property name from one reader, aggregated.

    The ``ExternalCall`` shape for ``RawRead``: grouped per
    ``(reader, name)`` with the site lines, kept only for names some
    repo callable or variable defines (a read of ``length`` matches
    nothing worth weighing). Not an edge: see ``RawRead``.

    Attributes:
        reader: Symbol id of the reading definition; module-level
            reads use the ``path::<module>`` convention.
        name: The property name read.
        lines: Sorted, deduplicated 1-based read-site lines.
    """

    reader: str
    name: str
    lines: list[int] = field(default_factory=list)


@dataclass
class HeritageEdge:
    """A resolved subtype -> supertype relationship.

    Attributes:
        subtype: Symbol id of the type declaring the heritage clause.
        supertype: Symbol id of the resolved base type/interface/trait.
        relation: ``"extends"`` / ``"implements"`` / ``"impl"`` /
            ``"embeds"`` — kept per-edge rather than collapsed into one
            undifferentiated kind, since "what does Foo extend" and
            "what does Foo implement" are different questions for a
            caller in languages that distinguish them (Java, TS), even
            though every relation collapses to the same subtype ->
            supertype graph shape for traversal purposes.
        lines: Sorted, deduplicated 1-based clause-site lines — almost
            always a single entry, kept as a list purely for shape
            parity with ``Edge.lines``.
    """

    subtype: str
    supertype: str
    relation: str
    lines: list[int] = field(default_factory=list)


@dataclass
class ModuleEdge:
    """A resolved file -> file import dependency.

    Attributes:
        importer: Repo-relative path of the importing file.
        imported: Repo-relative path of the imported file.
        names: Local names imported across this edge (deduplicated,
            sorted) — kept for disclosure ("imports X, Y from this
            file"), not used for graph traversal itself.
    """

    importer: str
    imported: str
    names: list[str] = field(default_factory=list)


@dataclass
class ModuleGraph:
    """Resolved file-to-file dependency graph.

    Built by ``resolver.resolve_imports()`` from every ``FileMap``'s
    ``imports`` — a separate resolution pass from the symbol-level
    call/reference/heritage graph, keyed on file paths rather than
    symbol ids (an import statement names a module/file, not a
    callable or type).

    Attributes:
        edges: Deduplicated resolved import edges.
        deps_out: File path -> sorted paths it imports.
        deps_in: File path -> sorted paths that import it.
        external: Per-file, the raw source strings that did not
            resolve to an in-repo file (stdlib/third-party/framework
            imports) — kept for disclosure, not traversal.
    """

    edges: list[ModuleEdge] = field(default_factory=list)
    deps_out: dict[str, list[str]] = field(default_factory=dict)
    deps_in: dict[str, list[str]] = field(default_factory=dict)
    external: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class CallGraph:
    """Resolution results across the whole repo.

    Attributes:
        edges: Deduplicated resolved edges.
        calls_out: Symbol id → sorted callee ids.
        calls_in: Symbol id → sorted caller ids.
        ambiguous: Per caller, the unresolved name and its candidate
            symbol ids.
        external: Calls whose target is outside the repo.
        referenced: Deduplicated resolved bare-reference edges — kept
            structurally separate from ``edges`` (see ``RawRef``); a
            reference is a "wired up as a value" fact, never a "this
            call site invoked it" fact.
        referenced_out: Symbol id → sorted ids it references (but
            does not call) as values.
        referenced_in: Symbol id → sorted ids that reference it (but
            do not call it) as a value.
        heritage: Deduplicated resolved subtype -> supertype edges
            (see ``RawHeritage``/``HeritageEdge``) — extends/implements/
            impl-for/embeds clauses, kept structurally separate from
            ``edges`` the same way ``referenced`` is: a heritage clause
            is neither a call nor a value reference.
        heritage_out: Symbol id (subtype) → sorted supertype ids.
        heritage_in: Symbol id (supertype) → sorted subtype ids.
        heritage_ambiguous: Per subtype, the unresolved supertype name
            and its candidate symbol ids — same ``(subtype, name,
            candidates)`` shape as ``ambiguous``.
        heritage_external: Heritage clauses whose supertype is outside
            the repo (``ExternalCall.caller`` = subtype id,
            ``.callee`` = the raw supertype text) — reused verbatim
            rather than a new type, since the shape fits exactly and a
            class extending a framework base class is a common,
            expected case here (unlike ``external``'s "large but
            usually uninteresting" role for calls).
        modules: Resolved file-to-file import dependency graph (see
            ``ModuleGraph``) — a distinct resolution domain from
            everything else on this dataclass (file paths, not symbol
            ids), attached here purely so every resolved-graph
            structure lives on the one object ``resolve()`` already
            returns, mirroring how ``resolve_refs()``/
            ``resolve_heritage()``'s results land on this same object
            rather than being threaded through every caller
            separately.
        throws: Deduplicated resolved caller -> raised-repo-type edges
            (see ``RawThrow``/``ThrowEdge``) — Python/Java/C++/JS/TS
            only, a scoped pilot (Rust/Go/C permanently excluded, not
            deferred).
        throws_out: Symbol id (or module pseudo-id) → sorted
            resolved raised-type ids.
        throws_ambiguous: Per caller, an unresolved raised-type name
            and its candidate symbol ids — same shape as ``ambiguous``,
            reserved for genuine same-name-in-two-files collisions.
        throws_external: Throw sites whose raised type is outside the
            repo (``ExternalCall.caller`` = caller id, ``.callee`` =
            the raw raised-expression text) — the common case, since
            most raised types are stdlib/third-party
            (``ValueError``, ``IOException``).
        throws_bare: Bare re-raise sites (Python bare ``raise``, C++
            bare ``throw;``) as ``(caller, path, line)`` — kept
            separate from ``throws_external`` since a bare re-raise's
            actual type depends on the enclosing handler, a data-flow
            fact this design's resolution pass doesn't track (not "no
            raised type," but "type not determinable here").
        catches: Every except/catch clause across the repo, resolved
            (see ``RawCatch``/``CatchSite``) — Python/Java/C++/JS/TS
            only, same scope as ``throws``.
        env_reads: Every statically-known environment-variable read
            call site across the repo (see ``EnvRead``) — populated
            straight from each file's ``FileMap.env_reads``, no
            resolver pass involved (the literal key text is already
            the fully-resolved fact).
        reads: Property reads grouped per reader and name (see
            ``ReadSite``), for the names some repo callable or
            variable defines. No resolver pass either, and never an
            edge (see ``RawRead``): ``unused`` reads this as dispatch
            evidence.
        heritage_synthetic_tiebreak_count: How many entries in
            ``heritage`` were resolved via the heritage crate-decoy
            tiebreak (``resolver._prefer_non_synthetic_crate_match``)
            rather than an unambiguous structural match — a
            convention-based guess about which of two same-named Rust
            crates is "the real one" when a crate-name hint collides
            across 2+ registered crate roots and exactly one candidate's
            ancestor path avoids a test-fixture/vendor marker. Surfaced
            so ``query subtypes``/``supertypes`` can disclose this
            lower-certainty resolution rather than blending it silently
            into every other, structurally-resolved edge.
        heritage_unplaced_subtype_count: How many Rust ``impl Trait for
            Type`` clauses (``extractor._heritage_rust_impl``'s
            ``subtype_name`` recovery path) named a ``Type`` not defined
            in the same file, and whose subject symbol still couldn't be
            placed uniquely within the clause's own crate (zero or 2+
            same-crate candidates for the written name) — dropped rather
            than guessed, and counted here the same way
            ``heritage_synthetic_tiebreak_count`` is, so it's visible
            how many were genuinely unplaceable rather than the count
            silently vanishing into "clause never happened."
    """

    edges: list[Edge] = field(default_factory=list)
    calls_out: dict[str, list[str]] = field(default_factory=dict)
    calls_in: dict[str, list[str]] = field(default_factory=dict)
    ambiguous: list[tuple[str, str, list[str]]] = field(default_factory=list)
    external: list[ExternalCall] = field(default_factory=list)
    referenced: list[Edge] = field(default_factory=list)
    referenced_out: dict[str, list[str]] = field(default_factory=dict)
    referenced_in: dict[str, list[str]] = field(default_factory=dict)
    heritage: list[HeritageEdge] = field(default_factory=list)
    heritage_out: dict[str, list[str]] = field(default_factory=dict)
    heritage_in: dict[str, list[str]] = field(default_factory=dict)
    heritage_ambiguous: list[tuple[str, str, list[str]]] = field(
        default_factory=list
    )
    heritage_external: list[ExternalCall] = field(default_factory=list)
    modules: ModuleGraph = field(default_factory=ModuleGraph)
    throws: list[ThrowEdge] = field(default_factory=list)
    throws_out: dict[str, list[str]] = field(default_factory=dict)
    throws_ambiguous: list[tuple[str, str, list[str]]] = field(
        default_factory=list
    )
    throws_external: list[ExternalCall] = field(default_factory=list)
    throws_bare: list[tuple[str, str, int]] = field(default_factory=list)
    catches: list[CatchSite] = field(default_factory=list)
    env_reads: list[EnvRead] = field(default_factory=list)
    reads: list[ReadSite] = field(default_factory=list)
    heritage_synthetic_tiebreak_count: int = 0
    heritage_unplaced_subtype_count: int = 0
