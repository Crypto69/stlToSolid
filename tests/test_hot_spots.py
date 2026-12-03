"""The two measured hot spots: the surface fitters hand scipy exact Jacobians
(no residual call per parameter per step), and tessellate_solid reads the
triangulation by index (no Python `for` over an OCC collection, which ends
in a slow C++ exception once per face)."""
import numpy as np
import pytest
import cadquery as cq


# --- exact Jacobians ------------------------------------------------------------

def _points(kind, rng, n=90, noise=0.003):
    """Noisy points on a known surface, with the seed arguments its fitter takes."""
    from stl_to_solid.features import _plane_basis
    a = rng.normal(size=3)
    a /= np.linalg.norm(a)
    b0, b1 = _plane_basis(a)
    o = rng.normal(scale=20, size=3)
    ang = rng.uniform(0, 4.0, n)
    ring = np.outer(np.cos(ang), b0) + np.outer(np.sin(ang), b1)
    a0 = a + rng.normal(scale=0.02, size=3)
    jitter = rng.normal(scale=noise, size=(n, 3))
    if kind == 'cone':
        h = rng.uniform(3, 12, n)
        return o + np.outer(h, a) + (h * np.tan(0.5))[:, None] * ring + jitter, (a0, 0.55)
    if kind == 'cylinder':
        h = rng.uniform(0, 9, n)
        return o + np.outer(h, a) + 4.0 * ring + jitter, (a0,)
    if kind == 'torus':
        v = rng.uniform(0, 6.28, n)
        P = o + (9.0 + 2.0 * np.cos(v))[:, None] * ring + np.outer(2.0 * np.sin(v), a) + jitter
        return P, (o + 0.05, a0, 9.3, 1.9)
    d = rng.normal(size=(n, 3))
    d /= np.linalg.norm(d, axis=1)[:, None]
    return o + 5.0 * d + jitter, ()


def _fitter(kind):
    from stl_to_solid import facegroups, features
    return {'cone': features.fit_cone, 'cylinder': features.fit_cylinder,
            'torus': features.fit_torus, 'sphere': facegroups.fit_sphere}[kind]


@pytest.mark.parametrize('kind', ['cone', 'cylinder', 'torus', 'sphere'])
def test_fitter_jacobian_is_exact(kind, monkeypatch):
    """Each fitter gives least_squares a Jacobian, and it is the derivative of
    the residual it gives: checked against finite differences at the start
    point and at a point off it."""
    import scipy.optimize
    from scipy.optimize._numdiff import approx_derivative
    seen = []
    real = scipy.optimize.least_squares

    def spy(fun, x0, *a, **kw):
        seen.append((fun, np.array(x0, float), kw.get('jac')))
        return real(fun, x0, *a, **kw)
    monkeypatch.setattr(scipy.optimize, 'least_squares', spy)
    rng = np.random.default_rng(5)
    for _ in range(4):
        P, seed = _points(kind, rng)
        assert _fitter(kind)(P, *seed) is not None
    assert len(seen) == 4
    for fun, x0, jac in seen:
        assert callable(jac), 'the fit fell back to a finite-difference Jacobian'
        for x in (x0, x0 + rng.normal(scale=0.02, size=len(x0))):
            want = approx_derivative(fun, x, method='3-point', rel_step=1e-6)
            assert jac(x) == pytest.approx(want, rel=2e-4, abs=2e-5)


@pytest.mark.parametrize('kind', ['cone', 'cylinder', 'torus', 'sphere'])
def test_fitter_calls_the_residual_once_per_step(kind, monkeypatch):
    """The point of the Jacobian: residual calls no longer grow with the
    number of parameters. A finite-difference fit calls the residual
    (parameters + 1) times per step; an exact one about once."""
    import scipy.optimize
    real = scipy.optimize.least_squares
    count = {}

    def spy(fun, x0, *a, **kw):
        def counted(x):
            count['f'] = count.get('f', 0) + 1
            return fun(x)
        sol = real(counted, x0, *a, **kw)
        count['steps'] = sol.nfev
        return sol
    monkeypatch.setattr(scipy.optimize, 'least_squares', spy)
    P, seed = _points(kind, np.random.default_rng(9))
    assert _fitter(kind)(P, *seed) is not None
    assert count['f'] <= count['steps'] + 3


def test_fits_recover_the_surface():
    rng = np.random.default_rng(2)
    P, seed = _points('cone', rng, noise=0.0)
    f = _fitter('cone')(P, *seed)
    assert f['half_angle'] == pytest.approx(0.5, abs=1e-6) and f['resid'] < 1e-6
    P, seed = _points('cylinder', rng, noise=0.0)
    f = _fitter('cylinder')(P, *seed)
    assert f['r'] == pytest.approx(4.0, abs=1e-6) and f['resid'] < 1e-6
    P, seed = _points('torus', rng, noise=0.0)
    f = _fitter('torus')(P, *seed)
    assert (f['R'], f['r']) == pytest.approx((9.0, 2.0), abs=1e-6) and f['resid'] < 1e-6
    P, seed = _points('sphere', rng, noise=0.0)
    f = _fitter('sphere')(P, *seed)
    assert f['r'] == pytest.approx(5.0, abs=1e-6) and f['resid'] < 1e-6


def test_point_on_the_axis_gives_a_finite_jacobian(monkeypatch):
    """A point exactly on the axis has no radial direction; its row must be
    finite (zero), not NaN, or the whole fit is thrown away."""
    import scipy.optimize
    real = scipy.optimize.least_squares
    seen = []

    def spy(fun, x0, *a, **kw):
        seen.append((np.array(x0, float), kw.get('jac')))
        return real(fun, x0, *a, **kw)
    monkeypatch.setattr(scipy.optimize, 'least_squares', spy)
    ang = np.linspace(0, 6.0, 40)
    P = np.column_stack([3 * np.cos(ang), 3 * np.sin(ang), np.linspace(0, 5, 40)])
    P = np.vstack([P, [0.0, 0.0, 2.0]])                 # on the axis
    from stl_to_solid.features import fit_cylinder
    fit_cylinder(P, [0, 0, 1])
    x0, jac = seen[0]
    x0[2:4] = 0.0                                       # put the axis through that point
    assert np.all(np.isfinite(jac(x0)))


# --- tessellate_solid -----------------------------------------------------------

def _cq_tessellate(shape, tol, ang):
    if not isinstance(shape, cq.Shape):
        shape = cq.Shape.cast(shape)
    verts, tris = shape.tessellate(tol, ang)
    return (np.array([(v.x, v.y, v.z) for v in verts], dtype=float),
            np.array(tris, dtype=np.int64).reshape(-1, 3))


def _shapes():
    plate = cq.Workplane('XY').box(30, 20, 5).faces('>Z').workplane().hole(6).edges('|Z').fillet(2)
    moved = plate.val().moved(cq.Location(cq.Vector(5, 6, 7), cq.Vector(1, 1, 0), 33))
    ball = cq.Solid.makeSphere(4)
    return {'workplane': lambda: plate,
            'moved': lambda: moved,
            'compound': lambda: cq.Compound.makeCompound([moved, ball]),
            'raw': lambda: cq.Solid.makeCone(5, 2, 8).wrapped}


@pytest.mark.parametrize('name', ['workplane', 'moved', 'compound', 'raw'])
def test_tessellate_solid_matches_cadquery(name):
    """Same vertices and triangles, in the same order, as Shape.tessellate:
    the deviation and volume gates downstream must not see a different mesh."""
    from stl_to_solid.pipeline import tessellate_solid
    make = _shapes()[name]
    got = tessellate_solid(make(), 0.02, 0.1)
    src = make()
    src = src.val() if hasattr(src, 'val') else src
    V, F = _cq_tessellate(src, 0.02, 0.1)
    assert len(F) > 0
    assert np.array_equal(got.vertices, V)
    assert np.array_equal(got.faces, F)


def test_tessellate_solid_does_not_loop_over_occ_collections(monkeypatch):
    """Guard for the slow path: tessellate_solid must not go through
    Shape.tessellate / Shape.Faces (one C++ exception per face)."""
    from stl_to_solid.pipeline import tessellate_solid

    def boom(*a, **k):
        raise AssertionError('went through the CadQuery iterator path')
    monkeypatch.setattr(cq.Shape, 'tessellate', boom)
    monkeypatch.setattr(cq.Shape, '_entities', boom)
    m = tessellate_solid(cq.Workplane('XY').box(4, 5, 6))
    assert len(m.faces) == 12 and m.volume == pytest.approx(120.0, rel=1e-9)
